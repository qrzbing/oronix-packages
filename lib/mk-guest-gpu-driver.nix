{
  pkgs,
  lib ? pkgs.lib,
  family,
  slug,
  tag,
  src,
  variantName ? slug,
  homepage ? null,
}:

let
  validFamilies = [
    "turnip"
    "panvk"
  ];
  _assertFamily =
    if builtins.elem family validFamilies then
      true
    else
      throw "oronix.lib.mkGuestGpuDriver: unsupported family '${toString family}' (expected 'turnip' or 'panvk')";

  safeToken =
    label: raw:
    let
      s = lib.strings.trim (toString raw);
    in
    if s == "" || builtins.stringLength s > 96 || builtins.match "[A-Za-z0-9._+-]+" s == null then
      throw "oronix.lib.mkGuestGpuDriver: invalid ${label} '${s}' (allowed: [A-Za-z0-9._+-], 1..96 chars)"
    else
      s;

  cleanSlug = safeToken "slug" slug;
  cleanTag = safeToken "tag" tag;
  isPanvk = family == "panvk";

  soName = if isPanvk then "libvulkan_panfrost.so" else "libvulkan_freedreno.so";
  icdName = if isPanvk then "panfrost_icd.aarch64.json" else "freedreno_icd.aarch64.json";
  defaultApiVer = if isPanvk then "1.4.363" else "1.4.370";
  defaultHomepage =
    if homepage != null && homepage != "" then
      homepage
    else if isPanvk then
      "https://github.com/zenithblue-oss/panvk-kbase-android"
    else
      "https://github.com/The412Banner/Banners-Turnip";
  expectedMachine =
    if pkgs.stdenv.hostPlatform.isAarch64 then
      "AArch64"
    else if pkgs.stdenv.hostPlatform.isx86_64 then
      "Advanced Micro Devices X86-64"
    else
      "";

  # Use lib.getLib exclusively so zero -dev headers are fetched; every runtime library
  # matches bases.desktop's nix-ld-libraries closure for fast offline repackaging.
  driverBuildInputs =
    map lib.getLib (
      (with pkgs; [
        zlib
        zstd
        libdrm
        wayland
        libxcb
        libx11
        libxshmfence
        stdenv.cc.cc
      ])
      ++ lib.optionals isPanvk (
        with pkgs;
        [
          expat
          spirv-tools
        ]
      )
    );

  driverPkg =
    assert _assertFamily;
    pkgs.stdenvNoCC.mkDerivation {
      pname = "${family}-oronix-${cleanSlug}";
      version = cleanTag;

      inherit src;

      nativeBuildInputs = [
        pkgs.autoPatchelfHook
        pkgs.patchelf
        pkgs.unzip
      ];

      buildInputs = driverBuildInputs;

      dontUnpack = true;
      dontStrip = true;

      installPhase = ''
        runHook preInstall
        tmpdir="$(mktemp -d)"
        trap 'rm -rf "$tmpdir"' EXIT

        so_path=""
        api_ver=${lib.escapeShellArg defaultApiVer}

        # Accept both ZIP archives and standalone .so files (detect by ZIP magic / unzip test).
        if unzip -q "$src" -d "$tmpdir" 2>/dev/null; then
          so_path="$(find "$tmpdir" -type f -name ${lib.escapeShellArg soName} | head -n 1)"
          if [ -z "$so_path" ]; then
            ${
              if isPanvk then
                ''so_path="$(find "$tmpdir" -type f \( -iname '*panfrost*.so' -o -iname '*panvk*.so' -o -iname '*vulkan*.so' \) | head -n 1)"''
              else
                ''so_path="$(find "$tmpdir" -type f \( -iname '*freedreno*.so' -o -iname '*turnip*.so' -o -iname '*vulkan*.so' \) | head -n 1)"''
            }
          fi
          if [ -z "$so_path" ]; then
            so_count="$(find "$tmpdir" -type f -name '*.so' | wc -l | tr -d ' ')"
            if [ "$so_count" = "1" ]; then
              so_path="$(find "$tmpdir" -type f -name '*.so' | head -n 1)"
            fi
          fi
          if [ -z "$so_path" ]; then
            echo "${family}-oronix-${cleanSlug}: ${soName} not found in archive" >&2
            exit 1
          fi

          ${
            if isPanvk then
              ''
                icd_src="$(find "$tmpdir" -type f -name 'panfrost_icd*.json' | head -n 1)"
                if [ -n "$icd_src" ]; then
                  parsed_ver="$(sed -n 's/.*"api_version"[[:space:]]*:[[:space:]]*"\([0-9][0-9.]*\)".*/\1/p' "$icd_src" | head -n 1)"
                  if [ -n "$parsed_ver" ]; then
                    api_ver="$parsed_ver"
                  fi
                fi
              ''
            else
              ''
                meta_path="$(find "$tmpdir" -type f -name 'meta.json' | head -n 1)"
                if [ -n "$meta_path" ]; then
                  parsed_ver="$(sed -n 's/.*"driverVersion"[[:space:]]*:[[:space:]]*"Vulkan[[:space:]]*\([0-9][0-9.]*\)".*/\1/p' "$meta_path" | head -n 1)"
                  if [ -n "$parsed_ver" ]; then
                    api_ver="$parsed_ver"
                  fi
                fi
              ''
          }
        else
          so_path="$src"
        fi

        mkdir -p "$out/lib" "$out/share/vulkan/icd.d"
        target_so="$out/lib/${soName}"
        cp "$so_path" "$target_so"
        chmod 0755 "$target_so"

        # Delegate ELF/ABI validation directly to Nix patchelf + readelf (no hand-rolled parsers).
        if ! needed="$(patchelf --print-needed "$target_so" 2>&1)"; then
          echo "ERROR: invalid Linux ELF Vulkan driver (.so): $needed" >&2
          exit 1
        fi

        ${lib.optionalString (expectedMachine != "") ''
          if command -v readelf >/dev/null 2>&1; then
            elf_hdr="$(readelf -h "$target_so" 2>/dev/null || true)"
            if [ -n "$elf_hdr" ] && ! printf '%s\n' "$elf_hdr" | grep -qF ${lib.escapeShellArg expectedMachine}; then
              echo "ERROR: incompatible ELF architecture (expected ${expectedMachine} Linux glibc driver)" >&2
              exit 1
            fi
          fi
        ''}

        # Reject Android Bionic Vulkan drivers with a clear hint before autoPatchelfHook runs.
        if printf '%s\n' "$needed" | grep -qxE 'liblog\.so|libandroid\.so|libnativewindow\.so' \
          || { printf '%s\n' "$needed" | grep -qx 'libc\.so' && ! printf '%s\n' "$needed" | grep -qx 'libc\.so\.6'; }; then
          echo "ERROR: Android Bionic Vulkan driver detected (expected Linux glibc driver for Guest; import Android .so/.zip under Host GPU Driver instead)" >&2
          exit 1
        fi

        # Scrub any dirty upstream build-host RUNPATH before autoPatchelfHook writes Nix store RUNPATH.
        patchelf --remove-rpath "$target_so" 2>/dev/null || true

        ${lib.optionalString isPanvk ''
          # Upstream links libSPIRV-Tools.so (5 C-API symbols); nixpkgs ships libSPIRV-Tools-shared.so.
          if printf '%s\n' "$needed" | grep -qx 'libSPIRV-Tools.so'; then
            patchelf --replace-needed libSPIRV-Tools.so libSPIRV-Tools-shared.so "$target_so"
          fi
        ''}

        cat > "$out/share/vulkan/icd.d/${icdName}" <<EOF
        {"file_format_version":"1.0.0","ICD":{"library_path":"$out/lib/${soName}","api_version":"$api_ver"}}
        EOF
        printf '%s\n' ${lib.escapeShellArg icdName} > "$out/share/vulkan/icd.d/.oronix-gpu-driver"
        ${lib.optionalString (!isPanvk) '': > "$out/share/vulkan/icd.d/.oronix-turnip"''}
        runHook postInstall
      '';

      meta = {
        description =
          if isPanvk then
            "Prebuilt glibc mali_kbase PanVK Vulkan ICD for Oronix (${variantName}, ${cleanTag})"
          else
            "Prebuilt glibc KGSL Turnip Vulkan ICD for Oronix (${variantName}, ${cleanTag})";
        homepage = defaultHomepage;
        platforms = [ pkgs.stdenv.hostPlatform.system ];
      };
    };

  openglDriverPkg = pkgs.buildEnv {
    name = "oronix-opengl-driver-${family}-${cleanSlug}-${cleanTag}";
    paths = [
      (lib.hiPrio driverPkg)
      (lib.lowPrio pkgs.mesa)
    ];
    pathsToLink = [
      "/lib"
      "/share/glvnd"
      "/share/vulkan"
      "/share/drirc.d"
    ];
    meta = {
      description =
        if isPanvk then
          "Oronix /run/opengl-driver environment combining PanVK (${variantName}) with Mesa fallback"
        else
          "Oronix /run/opengl-driver environment combining Turnip (${variantName}) with Mesa fallback";
      platforms = [ pkgs.stdenv.hostPlatform.system ];
    };
  };
in
{
  driver = driverPkg;
  openglDriver = openglDriverPkg;
}
