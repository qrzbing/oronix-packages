{
  pkgs,
  lib,
}:

let
  # Native aarch64 shared libraries resolved by Oronix's /lib/ld-linux-aarch64.so.1 (nix-ld)
  # via NIX_LD_LIBRARY_PATH (NEVER exported into global LD_LIBRARY_PATH, which breaks Alpine musl).
  # Note: pkgs.gtk2 is marked broken in nixpkgs; libgtk-x11-2.0.so.0 / libgdk-x11-2.0.so.0 are
  # extracted at runtime from Valve's own runtime_steamrtarm64_linuxarm64 package into a tail dir.
  steamArm64Libs = pkgs.buildEnv {
    name = "oronix-steam-arm64-libs";
    pathsToLink = [ "/lib" ];
    ignoreCollisions = true;
    paths = map lib.getLib (
      with pkgs;
      [
        stdenv.cc.cc
        zlib
        zstd
        brotli
        bzip2
        xz
        expat
        libffi
        libcap
        libxcrypt
        libssh2
        pciutils
        glib
        gdk-pixbuf
        pango
        cairo
        at-spi2-core
        at-spi2-atk
        gtk3
        dbus
        systemdLibs
        nss
        nspr
        cups
        ibus
        networkmanager
        fontconfig
        freetype
        libpng
        libjpeg
        libwebp
        # Graphics / X11 / Wayland / Vulkan
        libglvnd
        mesa
        libgbm
        libdrm
        libva
        libvdpau
        vulkan-loader
        wayland
        libxkbcommon
        libx11
        libxcb
        libxcomposite
        libxdamage
        libxext
        libxfixes
        libxi
        libxrandr
        libxrender
        libxtst
        libxcursor
        libxinerama
        libxscrnsaver
        libxshmfence
        libxkbfile
        libsm
        libice
        # Audio & Input
        libpulseaudio
        pipewire
        openal
        alsa-lib
        sdl2-compat
      ]
    );
  };

  steamArm64Tools = pkgs.buildEnv {
    name = "oronix-steam-arm64-tools";
    pathsToLink = [ "/bin" ];
    ignoreCollisions = true;
    paths = map lib.getBin (
      with pkgs;
      [
        coreutils
        curl
        findutils
        gawk
        gnugrep
        gnused
        lsof
        pciutils
        procps
        unzip
        util-linux
        xdg-utils
      ]
    );
  };

  caCertFile = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
  x11LocaleDir = "${pkgs.libx11}/share/X11/locale";
  vulkanLoaderLib = "${lib.getLib pkgs.vulkan-loader}/lib";
  lsofBin = "${lib.getBin pkgs.lsof}/bin/lsof";

  oronixSteamArm64 = pkgs.writeShellScriptBin "oronix-steam-arm64" ''
    set -eu

    TOOLS_BIN="${steamArm64Tools}/bin"
    LIBS_DIR="${steamArm64Libs}/lib"
    VULKAN_LIB="${vulkanLoaderLib}"
    LSOF_BIN="${lsofBin}"
    CA_CERT="${caCertFile}"
    X11_LOCALE="${x11LocaleDir}"
    CDN_LIST="https://client-update.steamstatic.com https://client-update.fastly.steamstatic.com https://client-update.akamai.steamstatic.com"

    export PATH="$TOOLS_BIN:''${PATH:-/usr/bin:/bin}"
    export SSL_CERT_FILE="''${SSL_CERT_FILE:-$CA_CERT}"
    export CURL_CA_BUNDLE="''${CURL_CA_BUNDLE:-$SSL_CERT_FILE}"

    STEAM_ROOT="''${ORONIX_STEAM_ROOT:-''${XDG_DATA_HOME:-$HOME/.local/share}/Steam}"
    LSOF_ROOT="''${ORONIX_STEAM_LSOF_ROOT:-}"
    COMPAT_DIR="$STEAM_ROOT/.oronix-compat-libs"
    SHIM_DIR="$STEAM_ROOT/.oronix-steamrt-shim"
    STAMP_FILE="$STEAM_ROOT/package/.oronix-arm64-installed"
    CHANNEL_FILE="$STEAM_ROOT/package/.oronix-arm64-channel"

    usage() {
      cat <<'EOF'
Usage:
  oronix-steam-arm64 [launch-flags...] [-- steam-args...]
  oronix-steam-arm64 setup [--channel linuxarm64|publicbeta|steamdeck_publicbeta|steamdeck_stable] [--repair] [--yes]
  oronix-steam-arm64 doctor
  oronix-steam-arm64 stop

Launch flags:
  --bigpicture   Launch Steam Deck / Big Picture UI (-gamepadui -steamdeck -steamos3)
  --gpu          Do not disable CEF GPU flags (for testing accelerated vs software CEF)
  --help, -h     Show this help message

Game GPU acceleration (Wayland + Turnip/Zink):
  Steam UI runs on X11 + softpipe, so child games inherit X11/softpipe unless restored.
  Set Steam Launch Options per game to restore Oronix Wayland GPU acceleration:
    oronix-gpu-run %command%
    oronix-gpu-run --no-x11 %command%   (also unsets DISPLAY, e.g. for Wine/Proton)
EOF
    }

    build_lib_path() {
      # Keep Turnip + newer Nix vulkan-loader first, then Valve's own steamrtarm64 libs
      # (libSDL3.so.0 with SDL_TryLockJoysticks, ANGLE libEGL.so/libGLESv2.so, codecs),
      # then clean Nix aarch64 system libs, and finally GTK2 compat shims at the tail.
      _p="/run/opengl-driver/lib:$VULKAN_LIB:$STEAM_ROOT/steamrtarm64:$STEAM_ROOT/steamrtarm64/panorama:$STEAM_ROOT/steamrtarm64/libs:$LIBS_DIR:$COMPAT_DIR"
      if [ -n "''${NIX_LD_LIBRARY_PATH:-}" ]; then
        _p="$_p:$NIX_LD_LIBRARY_PATH"
      fi
      printf '%s\n' "$_p"
    }

    ensure_links() {
      mkdir -p "$STEAM_ROOT/logs" "$STEAM_ROOT/package" "$HOME/.steam" "$COMPAT_DIR"
      ln -sfn "$STEAM_ROOT" "$HOME/.steam/root"
      ln -sfn "$STEAM_ROOT" "$HOME/.steam/steam"
      ln -sfn "$STEAM_ROOT/steamrtarm64" "$HOME/.steam/bin64"
      ln -sfn "$STEAM_ROOT/steamrtarm64" "$HOME/.steam/binarm64"
      ln -sfn "$STEAM_ROOT/linuxarm64" "$HOME/.steam/sdkarm64"
      [ -d "$STEAM_ROOT/steamrtarm64" ] && ln -sfn "$STEAM_ROOT/steamrtarm64" "$STEAM_ROOT/steamrtarm32"
      return 0
    }

    ensure_steamrt_shim() {
      _real="$STEAM_ROOT/steamrtarm64/pv-runtime/steam-runtime-steamrt"
      rm -rf "$SHIM_DIR"
      mkdir -p "$SHIM_DIR/bin"
      if [ -d "$_real" ]; then
        for _e in "$_real"/*; do
          [ -e "$_e" ] || continue
          _base="$(basename "$_e")"
          [ "$_base" = "bin" ] || ln -sfn "$_e" "$SHIM_DIR/$_base"
        done
        if [ -d "$_real/bin" ]; then
          for _e in "$_real/bin"/*; do
            [ -e "$_e" ] || continue
            ln -sfn "$_e" "$SHIM_DIR/bin/$(basename "$_e")"
          done
        fi
      fi
      rm -f "$SHIM_DIR/bin/steam-runtime-check-requirements" "$SHIM_DIR/bin/steam-runtime-launch-client"
      cat > "$SHIM_DIR/bin/steam-runtime-check-requirements" <<'SHIM_CHK'
#!/bin/sh
exit 0
SHIM_CHK
      cat > "$SHIM_DIR/bin/steam-runtime-launch-client" <<'SHIM_RUN'
#!/bin/sh
while [ "$#" -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    --directory=*) cd "''${1#--directory=}" || exit 127 ;;
    --env=*) export "''${1#--env=}" ;;
    --unset-env=*) unset "''${1#--unset-env=}" ;;
    --directory|--env|--unset-env)
      [ "$#" -ge 2 ] || exit 127
      case "$1" in
        --directory) cd "$2" || exit 127 ;;
        --env) export "$2" ;;
        --unset-env) unset "$2" ;;
      esac
      shift ;;
  esac
  shift
done
[ "$#" -gt 0 ] || exit 0
exec "$@"
SHIM_RUN
      chmod 755 "$SHIM_DIR/bin/steam-runtime-check-requirements" "$SHIM_DIR/bin/steam-runtime-launch-client"
      printf 'autospawn = no\n' > "$SHIM_DIR/pulse-client.conf"
    }

    # Steam's GetIPCConnectionDetails probes hardcoded lsof paths BEFORE PATH.
    # Oronix's Alpine Stage-0 rootfs ships /usr/bin/lsof -> /bin/busybox, whose output
    # breaks WebUITransport PID verification and rejects all steamwebhelper WebSockets.
    ensure_lsof() {
      [ -x "$LSOF_BIN" ] || return 0
      for _p in \
        "''${LSOF_ROOT}/usr/sbin/lsof" \
        "''${LSOF_ROOT}/usr/bin/lsof" \
        "''${LSOF_ROOT}/sbin/lsof" \
        "''${LSOF_ROOT}/bin/lsof"; do
        [ -L "$_p" ] || continue
        _tgt="$(readlink "$_p" 2>/dev/null || true)"
        case "$_tgt" in
          *busybox|/nix/store/*-lsof-*/bin/lsof)
            if [ "$_tgt" = "$LSOF_BIN" ]; then
              continue
            fi
            _dir="$(dirname "$_p")"
            if [ -w "$_dir" ]; then
              _tmp="$_p.oronix-tmp.$$"
              if ln -sfn "$LSOF_BIN" "$_tmp" && mv -f "$_tmp" "$_p"; then
                echo "Replaced $_p ($_tgt) -> $LSOF_BIN"
              else
                rm -f "$_tmp" 2>/dev/null || true
                echo "WARNING: Failed to replace $_p ($_tgt) with $LSOF_BIN; Steam WebSocket IPC auth may fail." >&2
              fi
            else
              echo "WARNING: $_p points to $_tgt and $_dir is not writable; Steam WebSocket IPC auth may reject connections." >&2
            fi
            ;;
        esac
      done
    }

    normalize_backslashes() {
      find "$STEAM_ROOT" -depth -name '*\\*' | while IFS= read -r _odd; do
        _fixed="$(printf '%s\n' "$_odd" | tr '\\' '/')"
        mkdir -p "$(dirname "$_fixed")"
        if [ -d "$_odd" ] && [ ! -L "$_odd" ]; then
          cp -a "$_odd/." "$_fixed/" && rm -rf "$_odd"
        else
          mv -f "$_odd" "$_fixed"
        fi
      done
    }

    link_compat_gtk2() {
      mkdir -p "$COMPAT_DIR"
      for _stem in libgtk-x11-2.0.so.0 libgdk-x11-2.0.so.0; do
        _found=""
        for _cand in "$COMPAT_DIR/$_stem".*; do
          if [ -f "$_cand" ]; then
            _found="$(basename "$_cand")"
            break
          fi
        done
        if [ -n "$_found" ]; then
          ln -sfn "$_found" "$COMPAT_DIR/$_stem"
        fi
      done
    }

    fetch_manifest() {
      _mname="$1"
      _out="$2"
      for _cdn in $CDN_LIST; do
        if curl -fsSL --connect-timeout 20 --max-time 60 "$_cdn/$_mname" -o "$_out"; then
          printf '%s\n' "$_cdn"
          return 0
        fi
      done
      return 1
    }

    fetch_file() {
      _rel="$1"
      _dest="$2"
      _sha="$3"
      _pref_cdn="$4"
      if [ -f "$_dest" ] && printf '%s  %s\n' "$_sha" "$_dest" | sha256sum -c --quiet 2>/dev/null; then
        return 0
      fi
      for _cdn in "$_pref_cdn" $CDN_LIST; do
        rm -f "$_dest.tmp"
        if curl -fL --progress-bar --connect-timeout 25 --retry 3 --retry-delay 3 "$_cdn/$_rel" -o "$_dest.tmp"; then
          if printf '%s  %s\n' "$_sha" "$_dest.tmp" | sha256sum -c --quiet 2>/dev/null; then
            mv -f "$_dest.tmp" "$_dest"
            return 0
          fi
          echo "Checksum mismatch for $_rel from $_cdn, retrying..." >&2
          rm -f "$_dest.tmp"
        fi
      done
      return 1
    }

    preflight_hw() {
      _ps="$(getconf PAGESIZE 2>/dev/null || echo 4096)"
      if [ "$_ps" != "4096" ]; then
        echo "ERROR: Valve ARM64 Steam requires a 4 KiB page kernel (detected ''${_ps} B)." >&2
        return 1
      fi
      if [ -r /proc/cpuinfo ] && ! grep -qw atomics /proc/cpuinfo 2>/dev/null; then
        echo "WARNING: CPU lacks ARMv8.1 LSE (atomics); Valve ARM64 Steam may crash with SIGILL." >&2
      fi
      return 0
    }

    extract_gtk2_from_runtime_zip() {
      _zip="$1"
      mkdir -p "$COMPAT_DIR"
      unzip -qo -j "$_zip" '*libgtk-x11-2.0.so.0*' '*libgdk-x11-2.0.so.0*' -d "$COMPAT_DIR" || true
      link_compat_gtk2
    }

    run_setup() {
      _channel="''${ORONIX_STEAM_CHANNEL:-linuxarm64}"
      _repair=0
      _yes="''${ORONIX_STEAM_ACCEPT_SSA:-0}"
      while [ "$#" -gt 0 ]; do
        case "$1" in
          --channel)
            [ "$#" -ge 2 ] || { echo "Missing value for --channel" >&2; exit 2; }
            _channel="$2"; shift 2 ;;
          --channel=*) _channel="''${1#--channel=}"; shift ;;
          --repair) _repair=1; shift ;;
          --yes|-y) _yes=1; shift ;;
          --help|-h) usage; exit 0 ;;
          *) echo "Unknown setup option: $1" >&2; exit 2 ;;
        esac
      done

      case "$_channel" in
        linuxarm64) _manifest="steam_client_linuxarm64" ;;
        publicbeta) _manifest="steam_client_publicbeta_linuxarm64" ;;
        steamdeck_publicbeta) _manifest="steam_client_steamdeck_publicbeta_linuxarm64" ;;
        steamdeck_stable) _manifest="steam_client_steamdeck_stable_linuxarm64" ;;
        *)
          echo "Unsupported channel '$_channel' (use: linuxarm64, publicbeta, steamdeck_publicbeta, steamdeck_stable)" >&2
          exit 2
          ;;
      esac

      preflight_hw || exit 1

      if [ "$_yes" != "1" ] && [ -t 0 ]; then
        echo "=== Oronix Native ARM64 Steam Bootstrap ==="
        echo "Target:  $STEAM_ROOT"
        echo "Channel: $_channel ($_manifest)"
        echo "This downloads proprietary Valve Steam client binaries directly from Valve's CDN."
        echo "By continuing, you agree to the Steam Subscriber Agreement (https://store.steampowered.com/subscriber_agreement/)."
        printf "Continue? [Y/n]: "
        IFS= read -r _ans || exit 1
        case "$_ans" in
          n|N|no|NO) echo "Cancelled."; exit 0 ;;
        esac
      fi

      _parts="$STEAM_ROOT/package/.oronix-parts"
      mkdir -p "$STEAM_ROOT/package" "$_parts"
      if [ "$_repair" = "1" ]; then
        rm -f "$STAMP_FILE" "$STEAM_ROOT/steam.pid" "$STEAM_ROOT/.crash"
        rm -rf "$_parts" "$COMPAT_DIR"
        mkdir -p "$_parts" "$COMPAT_DIR"
      fi

      _work="$(mktemp -d)"
      trap 'rm -rf "$_work"' EXIT

      echo "Fetching Valve manifest: $_manifest ..."
      _cdn="$(fetch_manifest "$_manifest" "$_work/manifest")" || {
        echo "ERROR: Failed to fetch $_manifest from Valve CDN." >&2
        exit 1
      }
      _ver="$(awk -F'"' '$2 == "version" { print $4; exit }' "$_work/manifest")"
      echo "Found Valve ARM64 build $_ver from $_cdn"

      awk -F'"' '
        /^\t"/ && NF >= 3 && $4 == "" { block = $2 }
        $2 == "file" { file[block] = $4 }
        $2 == "sha2" { sha[block] = $4 }
        $2 == "size" { size[block] = $4 }
        END {
          for (b in file) {
            if (b == "bins_androidarm64_linuxarm64") continue
            if (b ~ /_all$/ || b ~ /_linuxarm64_linuxarm64$/ || b == "runtime_steamrtarm64_linuxarm64") {
              print b, file[b], sha[b], size[b] + 0
            }
          }
        }
      ' "$_work/manifest" | sort > "$_work/parts.list"

      if [ ! -s "$_work/parts.list" ]; then
        echo "ERROR: No ARM64 packages found in $_manifest." >&2
        exit 1
      fi

      _total="$(wc -l < "$_work/parts.list" | tr -d ' ')"
      _idx=0
      while read -r _blk _file _sha _size; do
        _idx=$((_idx + 1))
        _mb=$(( (_size + 524288) / 1048576 ))
        if [ -f "$_parts/$_file.done" ]; then
          echo "[$_idx/$_total] $_blk (already unpacked)"
          continue
        fi
        echo "[$_idx/$_total] Downloading $_blk (~''${_mb} MiB)..."
        fetch_file "$_file" "$_parts/$_file" "$_sha" "$_cdn" || {
          echo "ERROR: Failed to download $_blk ($_file)." >&2
          exit 1
        }
        if [ "$_blk" = "runtime_steamrtarm64_linuxarm64" ]; then
          echo "[$_idx/$_total] Extracting GTK2 compat libs from $_blk..."
          extract_gtk2_from_runtime_zip "$_parts/$_file"
        else
          echo "[$_idx/$_total] Unpacking $_blk..."
          unzip -qo "$_parts/$_file" -d "$STEAM_ROOT"
        fi
        rm -f "$_parts/$_file"
        : > "$_parts/$_file.done"
      done < "$_work/parts.list"

      # Steam Deck channels do not include runtime_steamrtarm64_linuxarm64; fetch just GTK2 compat from linuxarm64.
      if [ ! -f "$COMPAT_DIR/libgtk-x11-2.0.so.0" ]; then
        echo "Fetching libgtk-x11-2.0 compat libs from steam_client_linuxarm64..."
        if _rt_cdn="$(fetch_manifest "steam_client_linuxarm64" "$_work/manifest-rt")"; then
          _rt_line="$(awk -F'"' '
            /^\t"/ && NF >= 3 && $4 == "" { block = $2 }
            $2 == "file" { file[block] = $4 }
            $2 == "sha2" { sha[block] = $4 }
            END { if ("runtime_steamrtarm64_linuxarm64" in file) print file["runtime_steamrtarm64_linuxarm64"], sha["runtime_steamrtarm64_linuxarm64"] }
          ' "$_work/manifest-rt")"
          if [ -n "$_rt_line" ]; then
            _rt_file="$(printf '%s\n' "$_rt_line" | awk '{print $1}')"
            _rt_sha="$(printf '%s\n' "$_rt_line" | awk '{print $2}')"
            if fetch_file "$_rt_file" "$_parts/$_rt_file" "$_rt_sha" "$_rt_cdn"; then
              extract_gtk2_from_runtime_zip "$_parts/$_rt_file"
              rm -f "$_parts/$_rt_file"
            fi
          fi
        fi
      fi

      echo "Normalizing archive paths and permissions..."
      normalize_backslashes
      chmod -R a+x "$STEAM_ROOT/steamrtarm64" "$STEAM_ROOT/linuxarm64" 2>/dev/null || true
      ensure_links
      ensure_steamrt_shim
      ensure_lsof

      case "$_channel" in
        steamdeck_*|publicbeta) printf '%s\n' "$_channel" > "$STEAM_ROOT/package/beta" ;;
        *) rm -f "$STEAM_ROOT/package/beta" ;;
      esac
      printf '%s\n' "$_channel" > "$CHANNEL_FILE"
      printf '%s\n' "$_ver" > "$STAMP_FILE"
      rm -rf "$_parts"

      echo "Done! Installed Valve ARM64 Steam build $_ver at $STEAM_ROOT."
      echo "Run 'oronix-steam-arm64 doctor' to verify shared libs, or 'oronix-steam-arm64' to start."
    }

    run_doctor() {
      echo "=== Oronix Native ARM64 Steam Doctor ==="
      echo "Arch:       $(uname -m)"
      echo "Page size:  $(getconf PAGESIZE 2>/dev/null || echo unknown) B (required: 4096)"
      if grep -qw atomics /proc/cpuinfo 2>/dev/null; then
        echo "ARMv8.1 LSE: yes (atomics)"
      else
        echo "ARMv8.1 LSE: NO (missing atomics -> likely SIGILL)"
      fi
      echo "nix-ld:     $(ls -l /lib/ld-linux-aarch64.so.1 2>/dev/null || echo MISSING)"
      echo "NIX_LD:     ''${NIX_LD:-unset}"
      echo "DISPLAY:    ''${DISPLAY:-unset} (xwayland-display: $(cat /run/user/0/xwayland-display 2>/dev/null || echo none))"
      echo "WAYLAND:    ''${WAYLAND_DISPLAY:-unset}"
      echo "Steam root: $STEAM_ROOT"
      grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null || true
      df -h "$STEAM_ROOT" "$HOME" /mnt/sdcard 2>/dev/null || true
      echo "Gamepads:   $(ls /dev/input/event* 2>/dev/null | wc -l | tr -d ' ') event device(s)"

      _lsof_hit=""
      for _p in \
        "''${LSOF_ROOT}/usr/sbin/lsof" \
        "''${LSOF_ROOT}/usr/bin/lsof" \
        "''${LSOF_ROOT}/sbin/lsof" \
        "''${LSOF_ROOT}/bin/lsof"; do
        if [ -x "$_p" ] || [ -L "$_p" ]; then
          _lsof_hit="$_p"
          break
        fi
      done
      if [ -n "$_lsof_hit" ]; then
        _lsof_tgt="$(readlink -f "$_lsof_hit" 2>/dev/null || readlink "$_lsof_hit" 2>/dev/null || printf '%s' "$_lsof_hit")"
        case "$_lsof_tgt" in
          *busybox)
            echo "ERROR: lsof ($_lsof_hit -> $_lsof_tgt) points to BusyBox; Steam WebSocket IPC auth will fail! Run 'oronix-steam-arm64 setup' or launch once to replace it."
            ;;
          *)
            if [ -x "$_lsof_hit" ]; then
              echo "OK: lsof ($_lsof_hit -> $_lsof_tgt)"
            else
              echo "ERROR: lsof ($_lsof_hit -> $_lsof_tgt) is broken or not executable."
            fi
            ;;
        esac
      elif _lsof_path="$(command -v lsof 2>/dev/null || true)" && [ -n "$_lsof_path" ]; then
        echo "OK: lsof (PATH: $_lsof_path)"
      else
        echo "ERROR: lsof not found."
      fi

      if [ -x "$STEAM_ROOT/steamrtarm64/steam" ]; then
        _lpath="$(build_lib_path)"
        echo
        echo "--- ldd -r library & symbol check ---"
        for _bin in \
          "$STEAM_ROOT/steamrtarm64/steam" \
          "$STEAM_ROOT/steamrtarm64/steamui.so" \
          "$STEAM_ROOT/steamrtarm64/vgui2_s.so" \
          "$STEAM_ROOT/steamrtarm64/steamclient.so" \
          "$STEAM_ROOT/steamrtarm64/steamservice.so" \
          "$STEAM_ROOT/steamrtarm64/chromehtml.so" \
          "$STEAM_ROOT/steamrtarm64/friendsui.so" \
          "$STEAM_ROOT/steamrtarm64/gameoverlayui.so" \
          "$STEAM_ROOT/steamrtarm64/libaudio.so" \
          "$STEAM_ROOT/steamrtarm64/steamwebhelper" \
          "$STEAM_ROOT/steamrtarm64/libcef.so" \
          "$STEAM_ROOT/steamrtarm64/steamsysinfo" \
          "$STEAM_ROOT/steamrtarm64/gldriverquery" \
          "$STEAM_ROOT/steamrtarm64/streaming_client"; do
          [ -f "$_bin" ] || continue
          _miss="$(LD_LIBRARY_PATH="$_lpath" ldd -r "$_bin" 2>&1 | grep -E 'not found|undefined symbol' || true)"
          if [ -z "$_miss" ]; then
            echo "OK:   $(basename "$_bin")"
          else
            echo "MISS: $(basename "$_bin")"
            printf '%s\n' "$_miss"
          fi
        done
      else
        echo
        echo "Steam ARM64 client is not installed yet. Run: oronix-steam-arm64 setup"
      fi
    }

    run_stop() {
      if [ -x "$STEAM_ROOT/steamrtarm64/steam" ]; then
        NIX_LD_LIBRARY_PATH="$(build_lib_path)" "$STEAM_ROOT/steamrtarm64/steam" -shutdown >/dev/null 2>&1 || true
      fi
      _i=0
      while [ "$_i" -lt 10 ]; do
        if ! pgrep -f 'steamrtarm64/(steam|steamwebhelper)' >/dev/null 2>&1; then
          echo "Steam ARM64 stopped cleanly."
          return 0
        fi
        sleep 0.5
        _i=$((_i + 1))
      done
      pkill -TERM -f 'steamrtarm64/(steam|steamwebhelper)' 2>/dev/null || true
      sleep 1
      pkill -KILL -f 'steamrtarm64/(steam|steamwebhelper)' 2>/dev/null || true
      echo "Steam ARM64 processes terminated."
    }

    case "''${1:-}" in
      setup) shift; run_setup "$@"; exit 0 ;;
      doctor) run_doctor; exit 0 ;;
      stop) run_stop; exit 0 ;;
      --help|-h) usage; exit 0 ;;
    esac

    BIGPICTURE=0
    USE_GPU=0
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --bigpicture) BIGPICTURE=1; shift ;;
        --gpu) USE_GPU=1; shift ;;
        --) shift; break ;;
        *) break ;;
      esac
    done

    if [ ! -x "$STEAM_ROOT/steamrtarm64/steam" ]; then
      run_setup
    fi

    preflight_hw || exit 1
    ensure_links
    link_compat_gtk2
    ensure_steamrt_shim
    ensure_lsof

    # Resolve Oronix xwayland-satellite DISPLAY when launched from a terminal shell.
    if [ -z "''${DISPLAY:-}" ]; then
      for _df in "''${XDG_RUNTIME_DIR:-}/xwayland-display" /run/user/0/xwayland-display; do
        if [ -r "$_df" ]; then
          _dval="$(tr -d '\r\n' < "$_df" 2>/dev/null || true)"
          case "$_dval" in
            :[0-9]*) export DISPLAY="$_dval"; break ;;
          esac
        fi
      done
    fi
    if [ -z "''${DISPLAY:-}" ]; then
      echo "WARNING: DISPLAY is unset (xwayland-satellite not running?); defaulting to :0." >&2
      export DISPLAY=":0"
    fi

    # Snapshot Oronix's original Wayland/GPU environment once before applying Steam's
    # X11 + softpipe UI overrides, so game child processes (via oronix-gpu-run or future
    # compatibilitytools.d wrappers) can cleanly restore Turnip Vulkan + Mesa Zink + Wayland.
    if [ -z "''${ORONIX_STEAM_ORIG_CAPTURED:-}" ]; then
      export ORONIX_STEAM_ORIG_CAPTURED=1
      export ORONIX_ORIG_WAYLAND_DISPLAY="''${WAYLAND_DISPLAY:-wayland-0}"
      export ORONIX_ORIG_MESA_LOADER_DRIVER_OVERRIDE="''${MESA_LOADER_DRIVER_OVERRIDE:-}"
      export ORONIX_ORIG_GALLIUM_DRIVER="''${GALLIUM_DRIVER:-}"
      export ORONIX_ORIG_NIX_LD_LIBRARY_PATH="''${NIX_LD_LIBRARY_PATH:-}"
      export ORONIX_ORIG_GIO_EXTRA_MODULES="''${GIO_EXTRA_MODULES:-}"
    fi

    # X11 client on Oronix shm Xwayland: clear Wayland-only Zink overrides, default to
    # softpipe instead of llvmpipe (LLVM 21 JIT emits SVE SIGILL on Armv9 cores without kernel SVE),
    # and force X11 backends so inherited Wayland vars from Oronix terminals (e.g. kitty) do not
    # break steamwebhelper ("SDL_Init failed: wayland not available").
    # Keep WAYLAND_DISPLAY, VK_ICD_FILENAMES, and LD_PRELOAD intact for game child processes.
    unset MESA_LOADER_DRIVER_OVERRIDE GIO_EXTRA_MODULES
    case "''${GALLIUM_DRIVER:-}" in
      ""|zink) export GALLIUM_DRIVER=softpipe ;;
    esac
    export SDL_VIDEODRIVER=x11
    export SDL_VIDEO_DRIVER=x11
    export GDK_BACKEND=x11

    # Avoid libpulse autospawn fork storms when running outside a PulseAudio session.
    if [ -z "''${PULSE_SERVER:-}" ] && [ -z "''${PULSE_CLIENTCONFIG:-}" ]; then
      export PULSE_CLIENTCONFIG="$SHIM_DIR/pulse-client.conf"
    fi

    export NIX_LD_LIBRARY_PATH="$(build_lib_path)"
    export STEAM_RUNTIME="''${STEAM_RUNTIME:-0}"
    export STEAM_STEAMRT_RECURSION_GUARD=1
    export STEAM_RUNTIME_STEAMRT="$SHIM_DIR"
    export PATH="$SHIM_DIR/bin:$PATH"
    export TMPDIR=/tmp
    export XLOCALEDIR="''${XLOCALEDIR:-$X11_LOCALE}"
    export GTK_IM_MODULE="''${GTK_IM_MODULE:-xim}"
    export SDL_JOYSTICK_DISABLE_UDEV="''${SDL_JOYSTICK_DISABLE_UDEV:-1}"
    export SDL_HINT_HIDAPI_LIBUSB="''${SDL_HINT_HIDAPI_LIBUSB:-0}"
    export SDL_VIDEO_X11_DGAMOUSE=0

    if [ -z "''${FONTCONFIG_FILE:-}" ]; then
      if [ -r "$HOME/.local/state/oronix/fonts.conf" ]; then
        export FONTCONFIG_FILE="$HOME/.local/state/oronix/fonts.conf"
      elif [ -r /root/.local/state/oronix/fonts.conf ]; then
        export FONTCONFIG_FILE=/root/.local/state/oronix/fonts.conf
      elif [ -r /etc/fonts/oronix-fonts.conf ]; then
        export FONTCONFIG_FILE=/etc/fonts/oronix-fonts.conf
      fi
    fi

    set -- "$@"
    if [ "$USE_GPU" = "0" ]; then
      set -- -cef-disable-gpu -cef-disable-gpu-compositing "$@"
    fi
    set -- -no-cef-sandbox -nochatui -nofriendsui "$@"

    if [ "$BIGPICTURE" = "1" ]; then
      set -- -gamepadui -steamdeck -steamos3 "$@"
    fi

    if [ -s "$STEAM_ROOT/package/beta" ]; then
      _beta="$(tr -d '\r\n' < "$STEAM_ROOT/package/beta")"
      case "$_beta" in
        steamdeck_*)
          if [ "$BIGPICTURE" = "0" ]; then
            set -- -steamdeck "$@"
          fi
          set -- -clientbeta "$_beta" "$@"
          ;;
        publicbeta)
          set -- -clientbeta "$_beta" "$@"
          ;;
      esac
    fi

    _restarts=0
    _max_restarts=5
    while :; do
      echo "Launching native ARM64 Steam (DISPLAY=$DISPLAY, log=$STEAM_ROOT/logs/steamwebhelper.log)..."
      _rc=0
      "$STEAM_ROOT/steamrtarm64/steam" "$@" || _rc=$?
      if [ "$_rc" -ne 42 ]; then
        exit "$_rc"
      fi
      _restarts=$((_restarts + 1))
      if [ "$_restarts" -gt "$_max_restarts" ]; then
        echo "ERROR: Steam requested restart (exit 42) more than $_max_restarts times; aborting loop." >&2
        exit 42
      fi
      echo "Steam exited with code 42 (self-update / restart $_restarts/$_max_restarts); refreshing shims and relaunching..."
      ensure_links
      link_compat_gtk2
      ensure_steamrt_shim
      ensure_lsof
    done
  '';

  oronixSteamcmdArm64 = pkgs.writeShellScriptBin "oronix-steamcmd-arm64" ''
    set -eu

    TOOLS_BIN="${steamArm64Tools}/bin"
    LIBS_DIR="${steamArm64Libs}/lib"
    CA_CERT="${caCertFile}"
    CDN_LIST="https://client-update.steamstatic.com https://client-update.fastly.steamstatic.com https://client-update.akamai.steamstatic.com"

    export PATH="$TOOLS_BIN:''${PATH:-/usr/bin:/bin}"
    export SSL_CERT_FILE="''${SSL_CERT_FILE:-$CA_CERT}"
    export CURL_CA_BUNDLE="''${CURL_CA_BUNDLE:-$SSL_CERT_FILE}"

    CMD_ROOT="''${ORONIX_STEAMCMD_ROOT:-''${XDG_DATA_HOME:-$HOME/.local/share}/steamcmd-arm64}"
    STAMP="$CMD_ROOT/.oronix-installed"

    if [ "''${1:-}" = "--reinstall" ]; then
      rm -rf "$CMD_ROOT"
      shift
    fi

    if [ ! -x "$CMD_ROOT/linuxarm64/steamcmd" ] || [ ! -f "$STAMP" ]; then
      _ps="$(getconf PAGESIZE 2>/dev/null || echo 4096)"
      if [ "$_ps" != "4096" ]; then
        echo "ERROR: Valve ARM64 steamcmd requires a 4 KiB page kernel (detected ''${_ps} B)." >&2
        exit 1
      fi
      mkdir -p "$CMD_ROOT"
      _work="$(mktemp -d)"
      trap 'rm -rf "$_work"' EXIT

      echo "Fetching steam_cmd_linuxarm64 manifest..."
      _cdn=""
      for _c in $CDN_LIST; do
        if curl -fsSL --connect-timeout 20 --max-time 60 "$_c/steam_cmd_linuxarm64" -o "$_work/manifest"; then
          _cdn="$_c"
          break
        fi
      done
      [ -n "$_cdn" ] || { echo "ERROR: Failed to fetch steam_cmd_linuxarm64." >&2; exit 1; }

      _ver="$(awk -F'"' '$2 == "version" { print $4; exit }' "$_work/manifest")"
      awk -F'"' '
        /^\t"/ && NF >= 3 && $4 == "" { block = $2 }
        $2 == "file" { file[block] = $4 }
        $2 == "sha2" { sha[block] = $4 }
        END { for (b in file) print b, file[b], sha[b] }
      ' "$_work/manifest" | sort > "$_work/parts.list"

      while read -r _blk _file _sha; do
        echo "Downloading $_blk..."
        curl -fL --progress-bar --connect-timeout 25 --retry 3 "$_cdn/$_file" -o "$_work/$_file"
        printf '%s  %s\n' "$_sha" "$_work/$_file" | sha256sum -c --quiet
        unzip -qo "$_work/$_file" -d "$CMD_ROOT"
        rm -f "$_work/$_file"
      done < "$_work/parts.list"

      chmod -R a+x "$CMD_ROOT/linuxarm64" 2>/dev/null || true
      printf '%s\n' "$_ver" > "$STAMP"
      echo "Installed native ARM64 steamcmd build $_ver at $CMD_ROOT."
    fi

    export NIX_LD_LIBRARY_PATH="/run/opengl-driver/lib:${vulkanLoaderLib}:$CMD_ROOT/linuxarm64:$LIBS_DIR''${NIX_LD_LIBRARY_PATH:+:$NIX_LD_LIBRARY_PATH}"
    exec "$CMD_ROOT/linuxarm64/steamcmd" "$@"
  '';

  oronixGpuRun = pkgs.writeShellScriptBin "oronix-gpu-run" ''
    set -eu

    usage() {
      cat <<'EOF'
Usage:
  oronix-gpu-run [options] [--] <command> [args...]
  oronix-gpu-run --print-env

Restore Oronix's native Wayland + Turnip Vulkan / Mesa Zink GPU environment for games
launched from Steam (whose UI runs under X11 + softpipe).

Options:
  --no-x11            Unset DISPLAY so Wayland-capable engines / Wine (winewayland.drv)
                      do not prefer Xwayland
  --keep-steam-libs   Keep Steam's NIX_LD_LIBRARY_PATH instead of restoring Oronix's original one
  --print-env         Print the restored display/GPU environment variables and exit (or before exec)
  --help, -h          Show this help message

Steam Launch Options examples:
  oronix-gpu-run %command%
  oronix-gpu-run --no-x11 %command%
EOF
    }

    NO_X11=0
    KEEP_STEAM_LIBS=0
    PRINT_ENV=0
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --no-x11|--wayland-only) NO_X11=1; shift ;;
        --keep-steam-libs) KEEP_STEAM_LIBS=1; shift ;;
        --print-env) PRINT_ENV=1; shift ;;
        --help|-h) usage; exit 0 ;;
        --) shift; break ;;
        -*)
          echo "ERROR: Unknown option: $1" >&2
          usage >&2
          exit 2
          ;;
        *) break ;;
      esac
    done

    export WAYLAND_DISPLAY="''${ORONIX_ORIG_WAYLAND_DISPLAY:-''${WAYLAND_DISPLAY:-wayland-0}}"
    export XDG_SESSION_TYPE=wayland
    export SDL_VIDEODRIVER=wayland
    export SDL_VIDEO_DRIVER=wayland
    export GDK_BACKEND=wayland
    export QT_QPA_PLATFORM="wayland;xcb"
    export MU_QT_QPA_PLATFORM="wayland;xcb"
    export MOZ_ENABLE_WAYLAND=1
    export ELECTRON_OZONE_PLATFORM_HINT=auto

    if [ -n "''${ORONIX_ORIG_MESA_LOADER_DRIVER_OVERRIDE:-}" ]; then
      export MESA_LOADER_DRIVER_OVERRIDE="$ORONIX_ORIG_MESA_LOADER_DRIVER_OVERRIDE"
    else
      export MESA_LOADER_DRIVER_OVERRIDE=zink
    fi

    if [ -n "''${ORONIX_ORIG_GALLIUM_DRIVER:-}" ] && [ "$ORONIX_ORIG_GALLIUM_DRIVER" != "softpipe" ]; then
      export GALLIUM_DRIVER="$ORONIX_ORIG_GALLIUM_DRIVER"
    else
      export GALLIUM_DRIVER=zink
    fi

    if [ -n "''${ORONIX_ORIG_GIO_EXTRA_MODULES:-}" ]; then
      export GIO_EXTRA_MODULES="$ORONIX_ORIG_GIO_EXTRA_MODULES"
    fi

    if [ "$KEEP_STEAM_LIBS" = "0" ] && [ -n "''${ORONIX_STEAM_ORIG_CAPTURED:-}" ]; then
      if [ -n "''${ORONIX_ORIG_NIX_LD_LIBRARY_PATH:-}" ]; then
        export NIX_LD_LIBRARY_PATH="$ORONIX_ORIG_NIX_LD_LIBRARY_PATH"
      else
        unset NIX_LD_LIBRARY_PATH
      fi
    fi

    if [ "$NO_X11" = "1" ]; then
      unset DISPLAY
    fi

    if [ "$PRINT_ENV" = "1" ]; then
      printf 'DISPLAY=%s\n' "''${DISPLAY:-}"
      printf 'WAYLAND_DISPLAY=%s\n' "''${WAYLAND_DISPLAY:-}"
      printf 'XDG_SESSION_TYPE=%s\n' "''${XDG_SESSION_TYPE:-}"
      printf 'SDL_VIDEODRIVER=%s\n' "''${SDL_VIDEODRIVER:-}"
      printf 'SDL_VIDEO_DRIVER=%s\n' "''${SDL_VIDEO_DRIVER:-}"
      printf 'GDK_BACKEND=%s\n' "''${GDK_BACKEND:-}"
      printf 'QT_QPA_PLATFORM=%s\n' "''${QT_QPA_PLATFORM:-}"
      printf 'MESA_LOADER_DRIVER_OVERRIDE=%s\n' "''${MESA_LOADER_DRIVER_OVERRIDE:-}"
      printf 'GALLIUM_DRIVER=%s\n' "''${GALLIUM_DRIVER:-}"
      printf 'VK_ICD_FILENAMES=%s\n' "''${VK_ICD_FILENAMES:-}"
      printf 'LD_PRELOAD=%s\n' "''${LD_PRELOAD:-}"
      printf 'NIX_LD_LIBRARY_PATH=%s\n' "''${NIX_LD_LIBRARY_PATH:-}"
      if [ "$#" -eq 0 ]; then
        exit 0
      fi
    fi

    if [ "$#" -eq 0 ]; then
      echo "ERROR: Missing command to run." >&2
      usage >&2
      exit 2
    fi

    exec "$@"
  '';
in
pkgs.buildEnv {
  name = "oronix-steam-arm64";
  paths = [
    oronixSteamArm64
    oronixSteamcmdArm64
    oronixGpuRun
  ];
  pathsToLink = [ "/bin" ];
  meta = {
    description = "Experimental native ARM64 Steam & SteamCMD runtime bootstrapper for Oronix (downloads official Valve binaries on first run)";
    license = lib.licenses.mit;
    platforms = [ "aarch64-linux" ];
  };
}
