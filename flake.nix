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
          wm-niri = import ./pkgs/wm-niri { inherit pkgs lib; };
          usb-tools = import ./pkgs/usb-tools { inherit pkgs lib; };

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
              wm-niri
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
            wm-niri
            usb-tools
            ;
        }
        // arm64Packages
        // presetPackages;
    in
    {
      lib = import ./lib;

      packages = forAllSystems mkPackages;

      legacyPackages = forAllSystems (
        system: pkgs: {
          bases = import ./lib/bases.nix { inherit pkgs lib; };
          mkGuestGpuDriver =
            args: (import ./lib/mk-guest-gpu-driver.nix ({ inherit pkgs lib; } // args)).openglDriver;
        }
      );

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
          wm-niri = ps.wm-niri;
          usb-tools = ps.usb-tools;
          usb-tools-check =
            pkgs.runCommand "oronix-usb-tools-check" { } ''
              set -euo pipefail
              for bin in oronix-usb oronix-usb-serial oronix-usb-flash; do
                test -x "${ps.usb-tools}/bin/$bin"
                "${ps.usb-tools}/bin/$bin" --help >/dev/null
                "${ps.usb-tools}/bin/$bin" --version >/dev/null
              done
              touch "$out"
            '';
          wm-niri-check =
            pkgs.runCommand "oronix-wm-niri-check" { } ''
              set -euo pipefail
              test -x "${ps.wm-niri}/bin/oronix-wm-niri"

              desktop="${ps.wm-niri}/share/applications/oronix-wm-niri.desktop"
              test -f "$desktop"
              grep -qx 'Type=Application' "$desktop"
              grep -qx 'Exec=oronix-wm-niri' "$desktop"
              grep -qx 'Icon=oronix-wm-niri' "$desktop"
              grep -qx 'Terminal=false' "$desktop"
              grep -qx 'X-Oronix-Desktop-WM=true' "$desktop"

              svg="${ps.wm-niri}/share/icons/hicolor/scalable/apps/oronix-wm-niri.svg"
              test -f "$svg"
              grep -q '<svg' "$svg"

              touch "$out"
            '';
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
          bases-check =
            let
              desk = self.legacyPackages.${system}.bases.desktop;
              cli = self.legacyPackages.${system}.bases.cli;
              deskRt = desk.runtime;
              deskCfg = desk.config;
              deskFonts = desk.fonts-conf;
              cliCfg = cli.config;
              cliRt = cli.runtime;
              _assertNames =
                assert desk.runtime.name == "oronix-runtime-desktop";
                assert deskCfg.name == "oronix-config-desktop";
                assert deskFonts.name == "oronix-fonts.conf";
                assert desk.opengl-driver.name == "oronix-opengl-driver";
                assert cliRt.name == "oronix-runtime-cli";
                assert cliCfg.name == "oronix-config-cli";
                assert !(cli ? fonts-conf);
                assert !(cli ? opengl-driver);
                true;
            in
            assert _assertNames;
            pkgs.runCommand "oronix-bases-check"
              {
                exportReferencesGraph = [
                  "cli-runtime-graph"
                  cliRt
                ];
              }
              ''
                set -euo pipefail

                # 1. File layout checks for bases.desktop.config and bases.cli.config
                for f in \
                  "${deskCfg}/profile.d/10-oronix-base.sh" \
                  "${deskCfg}/profile.d/20-oronix-desktop.sh" \
                  "${deskCfg}/profile.d/40-oronix-xdg-init.sh" \
                  "${deskCfg}/profile.d/50-oronix-user-dropin.sh" \
                  "${deskCfg}/templates/user-dirs.dirs" \
                  "${deskCfg}/xdg/menus/applications.menu"; do
                  test -f "$f"
                done

                for f in \
                  "${cliCfg}/profile.d/10-oronix-base.sh" \
                  "${cliCfg}/profile.d/40-oronix-xdg-init.sh" \
                  "${cliCfg}/profile.d/50-oronix-user-dropin.sh" \
                  "${cliCfg}/templates/user-dirs.dirs"; do
                  test -f "$f"
                done
                test ! -e "${cliCfg}/profile.d/20-oronix-desktop.sh"
                test ! -e "${cliCfg}/xdg/menus/applications.menu"
                test ! -e "${cliCfg}/xdg"

                # 2. POSIX sh syntax check on all generated profile.d scripts
                for f in "${deskCfg}/profile.d/"*.sh "${cliCfg}/profile.d/"*.sh; do
                  echo "Syntax checking $f"
                  sh -n "$f"
                done

                # Ensure default instance-env path is /etc/oronix/instance-env.sh
                grep -q '/etc/oronix/instance-env.sh' "${deskCfg}/profile.d/50-oronix-user-dropin.sh"
                grep -q '/etc/oronix/instance-env.sh' "${cliCfg}/profile.d/50-oronix-user-dropin.sh"

                # 3. XML parse check on fonts-conf and applications.menu
                ${pkgs.python3}/bin/python3 -c 'import sys, xml.etree.ElementTree as ET; ET.parse(sys.argv[1]); ET.parse(sys.argv[2])' \
                  "${deskFonts}" "${deskCfg}/xdg/menus/applications.menu"

                # 4. Verify bases.desktop.runtime build tools & bases.cli.runtime stays lean (no python3/desktop)
                test -x "${deskRt}/bin/unzip"
                test -x "${deskRt}/bin/patchelf"
                test -x "${deskRt}/bin/auto-patchelf"
                test -e "${deskRt}/share/oronix-build-tools/auto-patchelf-hook/nix-support/setup-hook"
                test -e "${deskRt}/share/oronix-build-tools/stdenv-no-cc/setup"

                test -x "${cliRt}/bin/bash"
                test -x "${cliRt}/bin/unzip"
                test -x "${cliRt}/bin/patchelf"
                test -r "${cliRt}/share/nix-ld/lib/ld.so"
                test -r "${cliRt}/lib/locale/locale-archive"
                test ! -e "${cliRt}/bin/auto-patchelf"
                test ! -e "${cliRt}/bin/Xwayland"
                test ! -e "${cliRt}/bin/xwayland-satellite"
                if grep -Ei 'xwayland|adwaita-icon-theme|hicolor-icon-theme|gsettings-desktop-schemas|oronix-alsa-pulse|python3|auto-patchelf' cli-runtime-graph; then
                  echo "ERROR: bases.cli.runtime closure unexpectedly references desktop or python3/auto-patchelf package!" >&2
                  exit 1
                fi

                # 5. Runtime tests for bases.desktop
                desk_home="$TMPDIR/desk-home"
                mkdir -p "$desk_home"
                desk_out="$(
                  env -i PATH="$PATH" HOME="$desk_home" ORONIX_CONFIG_DIR="${deskCfg}" ORONIX_RUNTIME_DIR="${cliRt}" \
                    sh -eu -c '
                      for f in "${deskCfg}/profile.d/"*.sh; do . "$f"; done
                      printf "GS=%s|A11Y=%s|AT=%s|SDLJ=%s|SDLH=%s|APP=%s|ALSOFT=%s|JAVA=%s|XDGCFG=%s" \
                        "''${GSETTINGS_BACKEND:-}" "''${GTK_A11Y:-}" "''${NO_AT_BRIDGE:-}" \
                        "''${SDL_JOYSTICK_DISABLE_UDEV:-}" "''${SDL_HINT_HIDAPI_LIBUSB:-}" \
                        "''${APPIMAGE_EXTRACT_AND_RUN:-}" "''${ALSOFT_DRIVERS-UNSET}" \
                        "''${_JAVA_AWT_WM_NONREPARENTING-UNSET}" "''${XDG_CONFIG_DIRS:-}"
                    '
                )"
                case "$desk_out" in
                  "GS=keyfile|A11Y=none|AT=1|SDLJ=1|SDLH=0|APP=1|ALSOFT=UNSET|JAVA=UNSET|XDGCFG="*"${deskCfg}/xdg"*) ;;
                  *)
                    echo "ERROR: bases.desktop defaults mismatch: [$desk_out]" >&2
                    exit 1
                    ;;
                esac

                # Conditional PULSE_SERVER/DISPLAY defaults and preserving pre-set non-empty values
                desk_preset_out="$(
                  env -i PATH="$PATH" HOME="$desk_home" ORONIX_CONFIG_DIR="${deskCfg}" ORONIX_RUNTIME_DIR="${cliRt}" \
                    PULSE_SERVER=unix:/tmp/pulse DISPLAY=:0 GSETTINGS_BACKEND=memory GTK_A11Y=atspi NO_AT_BRIDGE=0 \
                    sh -eu -c '
                      for f in "${deskCfg}/profile.d/"*.sh; do . "$f"; done
                      printf "GS=%s|A11Y=%s|AT=%s|ALSOFT=%s|JAVA=%s" \
                        "''${GSETTINGS_BACKEND:-}" "''${GTK_A11Y:-}" "''${NO_AT_BRIDGE:-}" \
                        "''${ALSOFT_DRIVERS:-}" "''${_JAVA_AWT_WM_NONREPARENTING:-}"
                    '
                )"
                expected_preset="GS=memory|A11Y=atspi|AT=0|ALSOFT=pulse,null|JAVA=1"
                if [ "$desk_preset_out" != "$expected_preset" ]; then
                  echo "ERROR: bases.desktop pre-set/conditional mismatch: got [$desk_preset_out], want [$expected_preset]" >&2
                  exit 1
                fi

                # Idempotent user-dirs.dirs + directory creation for bases.desktop
                test -f "$desk_home/.config/user-dirs.dirs"
                for d in Desktop Documents Downloads Music Pictures Public Templates Videos; do
                  test -d "$desk_home/$d"
                done
                printf '# desktop user edit\n' > "$desk_home/.config/user-dirs.dirs"
                env -i PATH="$PATH" HOME="$desk_home" ORONIX_CONFIG_DIR="${deskCfg}" \
                  sh -eu -c '. "${deskCfg}/profile.d/40-oronix-xdg-init.sh"'
                grep -qx '# desktop user edit' "$desk_home/.config/user-dirs.dirs"

                # Override precedence: desktop defaults < instance-env.sh < ~/.config/oronix/profile.sh
                inst_env="$TMPDIR/instance-env.sh"
                cat > "$inst_env" <<'INST'
                export GSETTINGS_BACKEND=dconf
                unset GTK_A11Y
                export ORONIX_LAYER_SHARED=from-instance
                export ORONIX_LAYER_INST=only-instance
                INST
                mkdir -p "$desk_home/.config/oronix"
                cat > "$desk_home/.config/oronix/profile.sh" <<'USR'
                export ORONIX_LAYER_SHARED=from-user
                export ORONIX_LAYER_USER=only-user
                USR
                desk_override_out="$(
                  env -i PATH="$PATH" HOME="$desk_home" ORONIX_CONFIG_DIR="${deskCfg}" \
                    ORONIX_RUNTIME_DIR="${cliRt}" ORONIX_INSTANCE_ENV_FILE="$inst_env" \
                    sh -eu -c '
                      for f in "${deskCfg}/profile.d/"*.sh; do . "$f"; done
                      printf "GS=%s|A11Y=%s|AT=%s|SHARED=%s|INST=%s|USER=%s" \
                        "''${GSETTINGS_BACKEND:-}" "''${GTK_A11Y-UNSET}" "''${NO_AT_BRIDGE:-}" \
                        "''${ORONIX_LAYER_SHARED:-}" "''${ORONIX_LAYER_INST:-}" "''${ORONIX_LAYER_USER:-}"
                    '
                )"
                expected_override="GS=dconf|A11Y=UNSET|AT=1|SHARED=from-user|INST=only-instance|USER=only-user"
                if [ "$desk_override_out" != "$expected_override" ]; then
                  echo "ERROR: bases.desktop override mismatch: got [$desk_override_out], want [$expected_override]" >&2
                  exit 1
                fi

                # 6. Runtime tests for bases.cli
                cli_home="$TMPDIR/cli-home"
                mkdir -p "$cli_home"
                cli_base_out="$(
                  env -i PATH="$PATH" HOME="$cli_home" ORONIX_CONFIG_DIR="${cliCfg}" ORONIX_RUNTIME_DIR="${cliRt}" \
                    sh -eu -c '
                      for f in "${cliCfg}/profile.d/"*.sh; do . "$f"; done
                      printf "GS=%s|A11Y=%s|AT=%s|NIXLD=%s|NIXLDLIB=%s|LOC=%s|SH=%s|PATH=%s" \
                        "''${GSETTINGS_BACKEND-UNSET}" "''${GTK_A11Y-UNSET}" "''${NO_AT_BRIDGE-UNSET}" \
                        "''${NIX_LD:-}" "''${NIX_LD_LIBRARY_PATH:-}" "''${LOCALE_ARCHIVE:-}" \
                        "''${SHELL:-}" "''${PATH:-}"
                    '
                )"
                case "$cli_base_out" in
                  "GS=UNSET|A11Y=UNSET|AT=UNSET|NIXLD=${cliRt}/share/nix-ld/lib/ld.so|NIXLDLIB=${cliRt}/share/nix-ld/lib|LOC=${cliRt}/lib/locale/locale-archive|SH=${cliRt}/bin/bash|PATH="*"${cliRt}/bin"*) ;;
                  *)
                    echo "ERROR: bases.cli base env mismatch: [$cli_base_out]" >&2
                    exit 1
                    ;;
                esac

                # Idempotent user-dirs.dirs seeding for bases.cli
                test -f "$cli_home/.config/user-dirs.dirs"
                for d in Desktop Documents Downloads Music Pictures Public Templates Videos; do
                  test -d "$cli_home/$d"
                done
                printf '# cli user edit\n' > "$cli_home/.config/user-dirs.dirs"
                env -i PATH="$PATH" HOME="$cli_home" ORONIX_CONFIG_DIR="${cliCfg}" \
                  sh -eu -c '. "${cliCfg}/profile.d/40-oronix-xdg-init.sh"'
                grep -qx '# cli user edit' "$cli_home/.config/user-dirs.dirs"

                # Drop-in sourcing for bases.cli (instance-env.sh -> ~/.config/oronix/profile.sh)
                mkdir -p "$cli_home/.config/oronix"
                cat > "$cli_home/.config/oronix/profile.sh" <<'CLIUSR'
                export ORONIX_LAYER_SHARED=from-cli-user
                export ORONIX_CLI_DROPIN=loaded
                CLIUSR
                cli_dropin_out="$(
                  env -i PATH="$PATH" HOME="$cli_home" ORONIX_CONFIG_DIR="${cliCfg}" \
                    ORONIX_RUNTIME_DIR="${cliRt}" ORONIX_INSTANCE_ENV_FILE="$inst_env" \
                    sh -eu -c '
                      for f in "${cliCfg}/profile.d/"*.sh; do . "$f"; done
                      printf "GS=%s|SHARED=%s|INST=%s|CLIUSR=%s" \
                        "''${GSETTINGS_BACKEND:-}" "''${ORONIX_LAYER_SHARED:-}" \
                        "''${ORONIX_LAYER_INST:-}" "''${ORONIX_CLI_DROPIN:-}"
                    '
                )"
                expected_cli_dropin="GS=dconf|SHARED=from-cli-user|INST=only-instance|CLIUSR=loaded"
                if [ "$cli_dropin_out" != "$expected_cli_dropin" ]; then
                  echo "ERROR: bases.cli drop-in mismatch: got [$cli_dropin_out], want [$expected_cli_dropin]" >&2
                  exit 1
                fi

                # Edge cases: custom XDG_CONFIG_HOME, empty HOME skips user drop-in, directory is not sourced
                custom_xdg="$TMPDIR/custom-xdg"
                mkdir -p "$custom_xdg/oronix" "$TMPDIR/dir-as-env"
                cat > "$custom_xdg/oronix/profile.sh" <<'XDGUSR'
                export ORONIX_CUSTOM_XDG=yes
                XDGUSR
                edge_out="$(
                  env -i PATH="$PATH" HOME="$cli_home" XDG_CONFIG_HOME="$custom_xdg" \
                    ORONIX_CONFIG_DIR="${cliCfg}" ORONIX_RUNTIME_DIR="${cliRt}" \
                    ORONIX_INSTANCE_ENV_FILE="$TMPDIR/dir-as-env" \
                    sh -eu -c '
                      . "${cliCfg}/profile.d/50-oronix-user-dropin.sh"
                      printf "XDG=%s" "''${ORONIX_CUSTOM_XDG:-}"
                    '
                )"
                if [ "$edge_out" != "XDG=yes" ]; then
                  echo "ERROR: custom XDG_CONFIG_HOME / dir guard mismatch: got [$edge_out]" >&2
                  exit 1
                fi
                nohome_out="$(
                  env -i PATH="$PATH" HOME="" XDG_CONFIG_HOME="$custom_xdg" \
                    ORONIX_CONFIG_DIR="${cliCfg}" ORONIX_RUNTIME_DIR="${cliRt}" \
                    sh -eu -c '
                      . "${cliCfg}/profile.d/50-oronix-user-dropin.sh"
                      printf "XDG=%s" "''${ORONIX_CUSTOM_XDG-UNSET}"
                    '
                )"
                if [ "$nohome_out" != "XDG=UNSET" ]; then
                  echo "ERROR: empty HOME should skip user drop-in, got [$nohome_out]" >&2
                  exit 1
                fi

                touch "$out"
              '';
          guest-gpu-builder-check =
            let
              dummyRawSo = pkgs.runCommand "dummy-turnip.so" { nativeBuildInputs = [ pkgs.stdenv.cc ]; } ''
                printf 'void* vk_icdGetInstanceProcAddr(void *a, const char *b) { (void)a; (void)b; return 0; }\n' > icd.c
                $CC -shared -fPIC icd.c -o "$out" -Wl,-rpath,/var/tmp/dirty-rpath
              '';
              dummyZip = pkgs.runCommand "dummy-panvk.zip" { nativeBuildInputs = [ pkgs.zip ]; } ''
                mkdir -p work
                cp "${dummyRawSo}" work/libvulkan_panfrost.so
                printf '{"file_format_version":"1.0.0","ICD":{"library_path":"libvulkan_panfrost.so","api_version":"1.4.377"}}\n' > work/panfrost_icd.aarch64.json
                (cd work && zip -q "$out" libvulkan_panfrost.so panfrost_icd.aarch64.json)
              '';
              turnipGl = self.legacyPackages.${system}.mkGuestGpuDriver {
                family = "turnip";
                slug = "local";
                tag = "deadbeef";
                src = dummyRawSo;
              };
              panvkGl = self.legacyPackages.${system}.mkGuestGpuDriver {
                family = "panvk";
                slug = "universal";
                tag = "v1.0-test";
                src = dummyZip;
              };
            in
            pkgs.runCommand "oronix-guest-gpu-builder-check"
              {
                nativeBuildInputs = [
                  pkgs.patchelf
                  pkgs.binutils
                ];
              }
              ''
                set -euo pipefail
                test -f "${turnipGl}/lib/libvulkan_freedreno.so"
                test -f "${turnipGl}/share/vulkan/icd.d/freedreno_icd.aarch64.json"
                test "$(cat "${turnipGl}/share/vulkan/icd.d/.oronix-gpu-driver")" = "freedreno_icd.aarch64.json"
                test -f "${turnipGl}/share/vulkan/icd.d/.oronix-turnip"
                ! readelf -d "${turnipGl}/lib/libvulkan_freedreno.so" | grep -q '/var/tmp/dirty-rpath'

                test -f "${panvkGl}/lib/libvulkan_panfrost.so"
                test -f "${panvkGl}/share/vulkan/icd.d/panfrost_icd.aarch64.json"
                grep -q '"1.4.377"' "${panvkGl}/share/vulkan/icd.d/panfrost_icd.aarch64.json"
                test "$(cat "${panvkGl}/share/vulkan/icd.d/.oronix-gpu-driver")" = "panfrost_icd.aarch64.json"
                test ! -e "${panvkGl}/share/vulkan/icd.d/.oronix-turnip"
                ! readelf -d "${panvkGl}/lib/libvulkan_panfrost.so" | grep -q '/var/tmp/dirty-rpath'

                touch "$out"
              '';
        }
      );
    };
}
