{
  description = "Official Oronix packages, Turnip/PanVK Vulkan drivers, and preset bundles";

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
          doctor = import ./pkgs/doctor { inherit pkgs lib; };
          gpu-tools = import ./pkgs/gpu-tools.nix { inherit pkgs lib; };
          ai-tools = import ./pkgs/ai-tools.nix { inherit pkgs lib; };

          arm64Packages = lib.optionalAttrs (system == "aarch64-linux") (
            let
              pkgsX86 = import nixpkgs { system = "x86_64-linux"; };
              box64-wine = import ./pkgs/box64-wine.nix {
                inherit pkgs pkgsX86 lib;
              };
              steam-arm64 = import ./pkgs/steam-arm64.nix {
                inherit pkgs lib;
              };
              turnipPackages = import ./pkgs/turnip { inherit pkgs lib; };
              panvkPackages = import ./pkgs/panvk { inherit pkgs lib; };
            in
            {
              inherit box64-wine steam-arm64;
            }
            // turnipPackages
            // panvkPackages
          );

          presetPackages = import ./pkgs/presets {
            inherit
              pkgs
              lib
              system
              doctor
              gpu-tools
              ai-tools
              ;
            box64-wine = arm64Packages.box64-wine or null;
            steam-arm64 = arm64Packages.steam-arm64 or null;
          };
        in
        {
          inherit
            fonts-conf
            doctor
            gpu-tools
            ai-tools
            ;
        }
        // arm64Packages
        // presetPackages;
    in
    {
      lib = import ./lib;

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
          doctor = ps.doctor;
          gpu-tools = ps.gpu-tools;
          ai-tools = ps.ai-tools;
          doctor-check =
            pkgs.runCommand "oronix-doctor-check" { } ''
              set -euo pipefail
              test -x "${ps.doctor}/bin/oronix-doctor"
              sh -n "${ps.doctor}/bin/oronix-doctor"
              libvk="$(sed -n 's/^export ORONIX_DOCTOR_LIBVULKAN="\(.*\)"$/\1/p' "${ps.doctor}/bin/oronix-doctor")"
              libegl="$(sed -n 's/^export ORONIX_DOCTOR_LIBEGL="\(.*\)"$/\1/p' "${ps.doctor}/bin/oronix-doctor")"
              test -n "$libvk" && test -f "$libvk"
              test -n "$libegl" && test -f "$libegl"

              desktop="${ps.doctor}/share/applications/oronix-doctor.desktop"
              test -f "$desktop"
              grep -qx 'Type=Application' "$desktop"
              grep -qx 'Exec=oronix-doctor' "$desktop"
              grep -qx 'Icon=oronix-doctor' "$desktop"
              grep -qx 'Terminal=true' "$desktop"

              svg="${ps.doctor}/share/icons/hicolor/scalable/apps/oronix-doctor.svg"
              test -f "$svg"
              grep -q '<svg' "$svg"

              if find "${ps.doctor}/share/oronix-doctor" \( -name '__pycache__' -o -name '*.pyc' \) | grep -q .; then
                echo "ERROR: __pycache__ or .pyc leaked into ${ps.doctor}/share/oronix-doctor" >&2
                exit 1
              fi

              work="$TMPDIR/doctor-test"
              mkdir -p "$work/pkgs/doctor" "$work/tests" "$TMPDIR/home" "$TMPDIR/run"
              ln -s "${ps.doctor}/share/oronix-doctor" "$work/pkgs/doctor/src"
              cp "${./tests/test_doctor_probes.py}" "$work/tests/test_doctor_probes.py"
              cp "${./tests/test_doctor_server.py}" "$work/tests/test_doctor_server.py"

              export HOME="$TMPDIR/home"
              export XDG_RUNTIME_DIR="$TMPDIR/run"
              export PYTHONPATH="${ps.doctor}/share/oronix-doctor"
              ${pkgs.python3}/bin/python3 -m unittest discover -s "$work/tests" -p 'test_doctor_*.py' -v

              touch "$out"
            '';
          shell-syntax =
            pkgs.runCommand "oronix-shell-syntax-check" { } ''
              for bin in "${ps.doctor}/bin/"* "${ps.gpu-tools}/bin/"* "${ps.ai-tools}/bin/"*; do
                echo "Checking $bin"
                sh -n "$bin"
              done
              test -x "${ps.gpu-tools}/bin/oronix-gpu-smoke"
              sh -n "${ps.gpu-tools}/bin/oronix-gpu-smoke"
              ${lib.optionalString (system == "aarch64-linux") ''
                for bin in \
                  "${ps.box64-wine}/bin/oronix-box64" \
                  "${ps.box64-wine}/bin/oronix-wine" \
                  "${ps.box64-wine}/bin/oronix-dxvk-setup" \
                  "${ps.box64-wine}/bin/oronix-wine-run" \
                  "${ps.box64-wine}/bin/oronix-wine-dxvk" \
                  "${ps.box64-wine}/bin/wineserver" \
                  "${ps.steam-arm64}/bin/oronix-steam-arm64" \
                  "${ps.steam-arm64}/bin/oronix-steamcmd-arm64" \
                  "${ps.steam-arm64}/bin/oronix-gpu-run"; do
                  echo "Checking $bin"
                  sh -n "$bin"
                done
              ''}
              touch "$out"
            '';
          mk-instance-check =
            let
              defaultInst = self.lib.mkInstance {
                inherit nixpkgs;
                systems = [ system ];
              };
              customInst = self.lib.mkInstance {
                inherit nixpkgs;
                systems = [ system ];
                modules = [
                  (
                    { pkgs, ... }:
                    {
                      env = {
                        EDITOR = "nvim";
                        ORONIX_TEST_INT = 42;
                        ORONIX_TEST_BOOL = true;
                        ORONIX_TEST_FALSE = false;
                        ORONIX_TEST_UNSET = null;
                        ORONIX_TEST_QUOTE = "a'b c";
                      };
                      shellInit = ''
                        export ORONIX_SHELL_INIT_RAN="yes"
                      '';
                      fonts.extraConfig = ''
                        <!-- custom fontconfig test -->
                      '';
                      apps = {
                        "demo-app" = {
                          env = {
                            DEMO_FROM_BASE = "base";
                            DEMO_SHARED = "from-base";
                            DEMO_DROP = null;
                          };
                          extraArgs = [
                            "--flag-one"
                            "two words"
                            "it's quoted"
                            ''say "hi"''
                            "$HOME/literal"
                            "back\\slash"
                          ];
                          preExec = ''
                            export DEMO_PRE_RAN="base"
                          '';
                        };
                        "builtin:demo-app" = {
                          env = {
                            DEMO_SHARED = "from-key";
                          };
                          extraArgs = [ "--from-key" ];
                          preExec = ''
                            export DEMO_PRE_RAN="''${DEMO_PRE_RAN:-}:key"
                          '';
                        };
                      };
                    }
                  )
                ];
              };
              defCfg = defaultInst.packages.${system}.config;
              defFonts = defaultInst.packages.${system}.fonts-conf;
              custCfg = customInst.packages.${system}.config;
              custFonts = customInst.packages.${system}.fonts-conf;
            in
            pkgs.runCommand "oronix-mk-instance-check" { } ''
              set -euo pipefail

              # 1. Default instance config & fonts-conf checks
              for f in "${defCfg}/profile.d/"*.sh "${defCfg}/bin/oronix-run"; do
                echo "Syntax checking $f"
                sh -n "$f"
              done
              test -x "${defCfg}/bin/oronix-run"
              test -f "${defCfg}/xdg/menus/applications.menu"
              test -f "${defCfg}/templates/user-dirs.dirs"
              ${pkgs.python3}/bin/python3 -c 'import sys, xml.etree.ElementTree as ET; ET.parse(sys.argv[1]); ET.parse(sys.argv[2]); ET.parse(sys.argv[3])' \
                "${defFonts}" "${custFonts}" "${defCfg}/xdg/menus/applications.menu"
              grep -q '<!-- custom fontconfig test -->' "${custFonts}"

              # 2. Custom instance profile.d runtime semantics (env, unset, shellInit, idempotent user-dirs)
              for f in "${custCfg}/profile.d/"*.sh "${custCfg}/apps/overrides/"*.sh "${custCfg}/bin/oronix-run"; do
                sh -n "$f"
              done
              test -f "${custCfg}/apps/overrides/demo-app.sh"
              test -f "${custCfg}/apps/overrides/builtin_c_demo-app.sh"

              tmp_home="$TMPDIR/home"
              mkdir -p "$tmp_home"
              out_env="$(
                env -i PATH="$PATH" HOME="$tmp_home" ORONIX_CONFIG_DIR="${custCfg}" ORONIX_TEST_UNSET=stale \
                  sh -c '
                    for f in "${custCfg}/profile.d/"*.sh; do . "$f"; done
                    printf "GS=%s|A11Y=%s|ED=%s|INT=%s|T=%s|F=%s|UN=%s|Q=%s|SI=%s" \
                      "''${GSETTINGS_BACKEND:-}" "''${GTK_A11Y:-}" "''${EDITOR:-}" \
                      "''${ORONIX_TEST_INT:-}" "''${ORONIX_TEST_BOOL:-}" "''${ORONIX_TEST_FALSE:-}" \
                      "''${ORONIX_TEST_UNSET-UNSET}" "''${ORONIX_TEST_QUOTE:-}" "''${ORONIX_SHELL_INIT_RAN:-}"
                  '
              )"
              expected_env="GS=keyfile|A11Y=none|ED=nvim|INT=42|T=1|F=0|UN=UNSET|Q=a'b c|SI=yes"
              if [ "$out_env" != "$expected_env" ]; then
                echo "ERROR: profile env mismatch: got [$out_env], want [$expected_env]" >&2
                exit 1
              fi

              # user-dirs.dirs seeded once and preserved across user edits
              test -f "$tmp_home/.config/user-dirs.dirs"
              test -d "$tmp_home/Documents"
              test -d "$tmp_home/Downloads"
              printf '# user custom\n' > "$tmp_home/.config/user-dirs.dirs"
              env -i PATH="$PATH" HOME="$tmp_home" ORONIX_CONFIG_DIR="${custCfg}" \
                sh -c '. "${custCfg}/profile.d/40-oronix-xdg-init.sh"'
              grep -qx '# user custom' "$tmp_home/.config/user-dirs.dirs"

              # 3. oronix-run applies execBase + --key overrides, unset, preExec, and quoted extraArgs
              probe_dir="$TMPDIR/probe-bin"
              mkdir -p "$probe_dir"
              cat > "$probe_dir/demo-app" <<'PROBE'
              #!/bin/sh
              printf 'BASE=%s|SHARED=%s|DROP=%s|PRE=%s|ARGS=' \
                "''${DEMO_FROM_BASE:-}" "''${DEMO_SHARED:-}" "''${DEMO_DROP-UNSET}" "''${DEMO_PRE_RAN:-}"
              for a in "$@"; do printf '[%s]' "$a"; done
              PROBE
              chmod 755 "$probe_dir/demo-app"

              run_out="$(
                env -i PATH="$probe_dir:$PATH" HOME="$tmp_home" ORONIX_CONFIG_DIR="${custCfg}" DEMO_DROP=yes \
                  "${custCfg}/bin/oronix-run" --key builtin:demo-app demo-app "user arg"
              )"
              expected_run='BASE=base|SHARED=from-key|DROP=UNSET|PRE=base:key|ARGS=[--flag-one][two words][it'\'''s quoted][say "hi"][$HOME/literal][back\slash][--from-key][user arg]'
              if [ "$run_out" != "$expected_run" ]; then
                echo "ERROR: oronix-run mismatch: got [$run_out], want [$expected_run]" >&2
                exit 1
              fi

              touch "$out"
            '';
        }
      );
    };
}
