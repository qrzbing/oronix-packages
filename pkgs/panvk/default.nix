{ pkgs, lib }:

let
  catalog = builtins.fromJSON (builtins.readFile ../../drivers/drivers.json);
  panvkFamily = (catalog.families or { }).panvk or { };

  validLatest = lib.filterAttrs (
    _: entry:
    (entry ? guest)
    && entry.guest != null
    && ((entry.guest.url or "") != "")
    && ((entry.guest.sha256 or "") != "")
  ) (panvkFamily.latest or { });

  mkPanvkPackage =
    variantName: entry:
    let
      slug = entry.slug;
      guest = entry.guest;
      tag = guest.tag or entry.tag;
    in
    pkgs.stdenvNoCC.mkDerivation {
      pname = "panvk-oronix-${slug}";
      version = tag;

      src = pkgs.fetchurl {
        url = guest.url;
        sha256 = guest.sha256;
      };

      nativeBuildInputs = [
        pkgs.autoPatchelfHook
        pkgs.patchelf
        pkgs.unzip
      ];

      buildInputs = with pkgs; [
        zlib
        libdrm
        wayland
        libxcb
        libx11
        libxshmfence
        expat
        (lib.getLib spirv-tools)
        stdenv.cc.cc.lib
      ];

      dontUnpack = true;
      dontStrip = true;

      installPhase = ''
        runHook preInstall
        tmpdir="$(mktemp -d)"
        unzip -q "$src" -d "$tmpdir"

        so_path="$(find "$tmpdir" -type f -name 'libvulkan_panfrost.so' | head -n 1)"
        if [ -z "$so_path" ]; then
          echo "panvk-oronix-${slug}: libvulkan_panfrost.so not found in archive" >&2
          exit 1
        fi

        api_ver="1.4.363"
        icd_src="$(find "$tmpdir" -type f -name 'panfrost_icd*.json' | head -n 1)"
        if [ -n "$icd_src" ]; then
          parsed_ver="$(sed -n 's/.*"api_version"[[:space:]]*:[[:space:]]*"\([0-9][0-9.]*\)".*/\1/p' "$icd_src" | head -n 1)"
          if [ -n "$parsed_ver" ]; then
            api_ver="$parsed_ver"
          fi
        fi

        mkdir -p "$out/lib" "$out/share/vulkan/icd.d"
        cp "$so_path" "$out/lib/libvulkan_panfrost.so"
        chmod 0755 "$out/lib/libvulkan_panfrost.so"

        # Scrub upstream build-host RUNPATH before autoPatchelfHook writes Nix store RUNPATH.
        patchelf --remove-rpath "$out/lib/libvulkan_panfrost.so"
        # Upstream links libSPIRV-Tools.so (5 C-API symbols); nixpkgs ships libSPIRV-Tools-shared.so.
        if patchelf --print-needed "$out/lib/libvulkan_panfrost.so" | grep -qx 'libSPIRV-Tools.so'; then
          patchelf --replace-needed libSPIRV-Tools.so libSPIRV-Tools-shared.so "$out/lib/libvulkan_panfrost.so"
        fi

        cat > "$out/share/vulkan/icd.d/panfrost_icd.aarch64.json" <<EOF
        {"file_format_version":"1.0.0","ICD":{"library_path":"$out/lib/libvulkan_panfrost.so","api_version":"$api_ver"}}
        EOF
        printf 'panfrost_icd.aarch64.json\n' > "$out/share/vulkan/icd.d/.oronix-gpu-driver"
        : > "$out/share/vulkan/icd.d/.oronix-turnip"
        rm -rf "$tmpdir"
        runHook postInstall
      '';

      meta = {
        description = "Prebuilt glibc mali_kbase PanVK Vulkan ICD for Oronix (${variantName}, ${tag})";
        homepage = "https://github.com/${panvkFamily.upstreamRepo or "zenithblue-oss/panvk-kbase-android"}";
        platforms = [ "aarch64-linux" ];
      };
    };

  mkOpenGlDriver =
    variantName: entry: panvkPkg:
    let
      slug = entry.slug;
      tag = (entry.guest.tag or entry.tag);
    in
    pkgs.buildEnv {
      name = "oronix-opengl-driver-panvk-${slug}-${tag}";
      paths = [
        (lib.hiPrio panvkPkg)
        (lib.lowPrio pkgs.mesa)
      ];
      pathsToLink = [
        "/lib"
        "/share/glvnd"
        "/share/vulkan"
        "/share/drirc.d"
      ];
      meta = {
        description = "Oronix /run/opengl-driver environment combining PanVK (${variantName}) with Mesa fallback";
        platforms = [ "aarch64-linux" ];
      };
    };

  perVariantAttrs = lib.mapAttrsToList (
    variantName: entry:
    let
      panvkPkg = mkPanvkPackage variantName entry;
      openglDriverPkg = mkOpenGlDriver variantName entry panvkPkg;
    in
    {
      "${entry.flakeAttr}" = panvkPkg;
      "${entry.openglDriverAttr}" = openglDriverPkg;
    }
  ) validLatest;
in
lib.foldl' (acc: item: acc // item) { } perVariantAttrs
