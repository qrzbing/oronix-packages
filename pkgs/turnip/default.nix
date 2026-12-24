{ pkgs, lib }:

let
  catalog = builtins.fromJSON (builtins.readFile ../../drivers/drivers.json);

  validLatest = lib.filterAttrs (
    _: entry:
    (entry ? guest)
    && entry.guest != null
    && ((entry.guest.url or "") != "")
    && ((entry.guest.sha256 or "") != "")
  ) (catalog.latest or { });

  mkTurnipPackage =
    variantName: entry:
    let
      slug = entry.slug;
      guest = entry.guest;
      tag = guest.tag or entry.tag;
    in
    pkgs.stdenvNoCC.mkDerivation {
      pname = "turnip-oronix-${slug}";
      version = tag;

      src = pkgs.fetchurl {
        url = guest.url;
        sha256 = guest.sha256;
      };

      nativeBuildInputs = [
        pkgs.autoPatchelfHook
        pkgs.unzip
      ];

      buildInputs = with pkgs; [
        zlib
        zstd
        libdrm
        wayland
        libxcb
        libx11
        libxshmfence
        stdenv.cc.cc.lib
      ];

      dontUnpack = true;
      dontStrip = true;

      installPhase = ''
        runHook preInstall
        tmpdir="$(mktemp -d)"
        unzip -q "$src" -d "$tmpdir"

        so_path="$(find "$tmpdir" -type f -name 'libvulkan_freedreno.so' | head -n 1)"
        if [ -z "$so_path" ]; then
          echo "turnip-oronix-${slug}: libvulkan_freedreno.so not found in archive" >&2
          exit 1
        fi

        api_ver="1.4.370"
        meta_path="$(find "$tmpdir" -type f -name 'meta.json' | head -n 1)"
        if [ -n "$meta_path" ]; then
          parsed_ver="$(sed -n 's/.*"driverVersion"[[:space:]]*:[[:space:]]*"Vulkan[[:space:]]*\([0-9][0-9.]*\)".*/\1/p' "$meta_path" | head -n 1)"
          if [ -n "$parsed_ver" ]; then
            api_ver="$parsed_ver"
          fi
        fi

        mkdir -p "$out/lib" "$out/share/vulkan/icd.d"
        cp "$so_path" "$out/lib/libvulkan_freedreno.so"
        chmod 0755 "$out/lib/libvulkan_freedreno.so"
        cat > "$out/share/vulkan/icd.d/freedreno_icd.aarch64.json" <<EOF
        {"file_format_version":"1.0.0","ICD":{"library_path":"$out/lib/libvulkan_freedreno.so","api_version":"$api_ver"}}
        EOF
        printf 'freedreno_icd.aarch64.json\n' > "$out/share/vulkan/icd.d/.oronix-gpu-driver"
        : > "$out/share/vulkan/icd.d/.oronix-turnip"
        rm -rf "$tmpdir"
        runHook postInstall
      '';

      meta = {
        description = "Prebuilt glibc KGSL Turnip Vulkan ICD for Oronix (${variantName}, ${tag})";
        homepage = "https://github.com/${catalog.upstreamRepo or "The412Banner/Banners-Turnip"}";
        platforms = [ "aarch64-linux" ];
      };
    };

  mkOpenGlDriver =
    variantName: entry: turnipPkg:
    let
      slug = entry.slug;
      tag = (entry.guest.tag or entry.tag);
    in
    pkgs.buildEnv {
      name = "oronix-opengl-driver-turnip-${slug}-${tag}";
      paths = [
        (lib.hiPrio turnipPkg)
        (lib.lowPrio pkgs.mesa)
      ];
      pathsToLink = [
        "/lib"
        "/share/glvnd"
        "/share/vulkan"
        "/share/drirc.d"
      ];
      meta = {
        description = "Oronix /run/opengl-driver environment combining Turnip (${variantName}) with Mesa fallback";
        platforms = [ "aarch64-linux" ];
      };
    };

  perVariantAttrs = lib.mapAttrsToList (
    variantName: entry:
    let
      turnipPkg = mkTurnipPackage variantName entry;
      openglDriverPkg = mkOpenGlDriver variantName entry turnipPkg;
    in
    {
      "${entry.flakeAttr}" = turnipPkg;
      "${entry.openglDriverAttr}" = openglDriverPkg;
    }
  ) validLatest;
in
lib.foldl' (acc: item: acc // item) { } perVariantAttrs
