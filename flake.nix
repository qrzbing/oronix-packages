{
  description = "Official Oronix packages, Turnip KGSL Vulkan drivers, and preset bundles";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      systems = [
        "aarch64-linux"
        "x86_64-linux"
      ];
      forAllSystems =
        f: lib.genAttrs systems (system: f system (import nixpkgs { inherit system; }));

      mkPackages =
        system: pkgs:
        let
          fonts-conf = import ./pkgs/fonts-conf.nix { inherit pkgs; };
          gpu-tools = import ./pkgs/gpu-tools.nix { inherit pkgs lib; };
          ai-tools = import ./pkgs/ai-tools.nix { inherit pkgs lib; };

          arm64Packages = lib.optionalAttrs (system == "aarch64-linux") (
            let
              pkgsX86 = import nixpkgs { system = "x86_64-linux"; };
              box64-wine = import ./pkgs/box64-wine.nix {
                inherit pkgs pkgsX86 lib;
              };
              turnipPackages = import ./pkgs/turnip { inherit pkgs lib; };
            in
            {
              inherit box64-wine;
            }
            // turnipPackages
          );

          presetPackages = import ./pkgs/presets {
            inherit
              pkgs
              lib
              system
              gpu-tools
              ai-tools
              ;
            box64-wine = arm64Packages.box64-wine or null;
          };
        in
        {
          inherit
            fonts-conf
            gpu-tools
            ai-tools
            ;
        }
        // arm64Packages
        // presetPackages;
    in
    {
      packages = forAllSystems mkPackages;

      overlays.default =
        final: prev:
        let
          system = prev.stdenv.hostPlatform.system;
        in
        lib.optionalAttrs (builtins.elem system systems) (mkPackages system final);

      checks = forAllSystems (
        system: pkgs:
        let
          ps = self.packages.${system};
        in
        {
          fonts-conf = ps.fonts-conf;
          gpu-tools = ps.gpu-tools;
          ai-tools = ps.ai-tools;
          shell-syntax =
            pkgs.runCommand "oronix-shell-syntax-check" { } ''
              for bin in "${ps.gpu-tools}/bin/"* "${ps.ai-tools}/bin/"*; do
                echo "Checking $bin"
                sh -n "$bin"
              done
              ${lib.optionalString (system == "aarch64-linux") ''
                for bin in \
                  "${ps.box64-wine}/bin/oronix-box64" \
                  "${ps.box64-wine}/bin/oronix-wine" \
                  "${ps.box64-wine}/bin/oronix-dxvk-setup" \
                  "${ps.box64-wine}/bin/oronix-wine-run" \
                  "${ps.box64-wine}/bin/oronix-wine-dxvk" \
                  "${ps.box64-wine}/bin/wineserver"; do
                  echo "Checking $bin"
                  sh -n "$bin"
                done
              ''}
              touch "$out"
            '';
        }
      );
    };
}
