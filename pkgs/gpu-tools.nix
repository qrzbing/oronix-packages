{ pkgs, lib }:

pkgs.runCommand "oronix-gpu-tools"
  {
    meta = {
      description = "Oronix GPU Vulkan & EGL inspection and smoke-test helper scripts";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"

    cat > "$out/bin/oronix-gpu-info" <<'ORONIX_GPU_INFO_EOF'
    #!/bin/sh
    vulkaninfo --summary || true
    echo
    eglinfo -p wayland -B
    ORONIX_GPU_INFO_EOF

    cat > "$out/bin/oronix-gpu-smoke" <<'ORONIX_GPU_SMOKE_EOF'
    #!/bin/sh
    set -u

    REPORT=0
    LOG_FILE="/tmp/oronix-gpu-smoke.log"

    while [ "$#" -gt 0 ]; do
      case "$1" in
        --report)
          REPORT=1
          ;;
        -h|--help)
          cat <<'USAGE'
    Usage: oronix-gpu-smoke [--report]

    Run a 7-step timeout-guarded GPU/Vulkan/Wayland smoke test:
      1. Runtime environment, ICD & wl-dmabuf markers
      2. GPU & dma_heap device nodes (/dev/mali0, /dev/kgsl-3d0, /dev/dma_heap/*)
      3. Vulkan summary (vulkaninfo --summary)
      4. Wayland EGL / Zink info (eglinfo -p wayland -B)
      5. Wayland Vulkan cube (vkcube / vkcube-wayland)
      6. Wayland OpenGL / Zink benchmark (glmark2-wayland)
      7. Firefox Wayland smoke launch (isolated temp profile)

    Options:
      --report    Save full report to /tmp/oronix-gpu-smoke.log
      -h, --help  Show this help message
    USAGE
          exit 0
          ;;
        *)
          echo "Unknown option: $1 (use --help)" >&2
          exit 2
          ;;
      esac
      shift
    done

    run_timed() {
      secs="$1"
      shift
      if command -v timeout >/dev/null 2>&1; then
        timeout "$secs" "$@"
        return $?
      fi
      "$@" &
      cmd_pid=$!
      ( sleep "$secs" 2>/dev/null && kill "$cmd_pid" 2>/dev/null ) &
      wd_pid=$!
      wait "$cmd_pid"
      rc=$?
      kill "$wd_pid" 2>/dev/null || true
      wait "$wd_pid" 2>/dev/null || true
      return "$rc"
    }

    run_smoke() {
      PASS=0
      WARN=0
      FAIL=0
      SKIP=0

      echo "=== Oronix GPU Smoke Test ==="
      echo "Date: $(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || date)"
      echo "Kernel: $(uname -a 2>/dev/null || echo unknown)"
      echo

      # Step 1: Environment, /run/opengl-driver & wl-dmabuf markers
      echo "[1/7] Runtime & GPU environment"
      echo "  WAYLAND_DISPLAY=''${WAYLAND_DISPLAY:-<unset>}"
      echo "  DISPLAY=''${DISPLAY:-<unset>}"
      echo "  XDG_RUNTIME_DIR=''${XDG_RUNTIME_DIR:-<unset>}"
      echo "  VK_ICD_FILENAMES=''${VK_ICD_FILENAMES:-<unset>}"
      echo "  VK_DRIVER_FILES=''${VK_DRIVER_FILES:-<unset>}"
      echo "  MESA_LOADER_DRIVER_OVERRIDE=''${MESA_LOADER_DRIVER_OVERRIDE:-<unset>}"
      echo "  GALLIUM_DRIVER=''${GALLIUM_DRIVER:-<unset>}"
      echo "  PANVK_KBASE_DRI3=''${PANVK_KBASE_DRI3:-<unset>}"
      echo "  LD_PRELOAD=''${LD_PRELOAD:-<unset>}"
      if [ -L /run/opengl-driver ]; then
        echo "  /run/opengl-driver -> $(readlink /run/opengl-driver 2>/dev/null || echo unreadable)"
      elif [ -d /run/opengl-driver ]; then
        echo "  /run/opengl-driver -> directory"
      else
        echo "  /run/opengl-driver -> <missing>"
      fi
      if [ -f /run/opengl-driver/share/vulkan/icd.d/.oronix-gpu-driver ]; then
        echo "  .oronix-gpu-driver: $(cat /run/opengl-driver/share/vulkan/icd.d/.oronix-gpu-driver 2>/dev/null || true)"
      fi
      if [ -f /etc/oronix/vk-icd ]; then
        echo "  /etc/oronix/vk-icd: $(cat /etc/oronix/vk-icd 2>/dev/null || true)"
      fi
      rt_dir="''${XDG_RUNTIME_DIR:-/run/user/0}"
      if [ -e "$rt_dir/wl-dmabuf" ]; then
        echo "  wl-dmabuf marker: present ($rt_dir/wl-dmabuf)"
      else
        echo "  wl-dmabuf marker: absent ($rt_dir/wl-dmabuf)"
      fi
      echo "  => [PASS] Environment collected"
      PASS=$((PASS + 1))
      echo

      # Step 2: GPU & dma_heap device nodes
      echo "[2/7] GPU & dma_heap device nodes"
      gpu_node_ok=0
      for dev in /dev/mali0 /dev/kgsl-3d0 /dev/dma_heap/system /dev/dma_heap/system-uncached /dev/dri/renderD128; do
        if [ -e "$dev" ]; then
          perm="$(ls -l "$dev" 2>/dev/null || echo "$dev")"
          r_flag="no"
          w_flag="no"
          [ -r "$dev" ] && r_flag="yes"
          [ -w "$dev" ] && w_flag="yes"
          echo "  $dev: exists (r=$r_flag w=$w_flag) | $perm"
          case "$dev" in
            /dev/mali0|/dev/kgsl-3d0|/dev/dri/renderD128)
              [ "$r_flag" = "yes" ] && gpu_node_ok=1
              ;;
          esac
        else
          echo "  $dev: absent"
        fi
      done
      if [ "$gpu_node_ok" -eq 1 ]; then
        echo "  => [PASS] Readable GPU device node detected"
        PASS=$((PASS + 1))
      else
        echo "  => [WARN] No readable /dev/mali0, /dev/kgsl-3d0, or /dev/dri/renderD128"
        WARN=$((WARN + 1))
      fi
      echo

      # Step 3: vulkaninfo --summary (15s timeout)
      echo "[3/7] Vulkan summary (vulkaninfo --summary, timeout 15s)"
      if ! command -v vulkaninfo >/dev/null 2>&1; then
        echo "  => [SKIP] vulkaninfo not found in PATH"
        SKIP=$((SKIP + 1))
      else
        vk_out="$(run_timed 15 vulkaninfo --summary 2>&1)"
        vk_rc=$?
        printf '%s\n' "$vk_out" | head -n 45
        if [ "$vk_rc" -ne 0 ]; then
          echo "  => [FAIL] vulkaninfo exited with code $vk_rc"
          FAIL=$((FAIL + 1))
        elif printf '%s\n' "$vk_out" | grep -qiE 'panvk|panfrost|mali|immortalis|turnip|adreno|freedreno'; then
          echo "  => [PASS] Hardware Vulkan driver detected"
          PASS=$((PASS + 1))
        elif printf '%s\n' "$vk_out" | grep -qi 'llvmpipe'; then
          echo "  => [WARN] Only software Vulkan (llvmpipe) detected"
          WARN=$((WARN + 1))
        else
          echo "  => [WARN] Vulkan initialized, but hardware driver not recognized"
          WARN=$((WARN + 1))
        fi
      fi
      echo

      # Step 4: Wayland EGL / Zink info (15s timeout)
      echo "[4/7] Wayland EGL / Zink info (eglinfo -p wayland -B, timeout 15s)"
      if [ -z "''${WAYLAND_DISPLAY:-}" ]; then
        echo "  => [SKIP] WAYLAND_DISPLAY is unset"
        SKIP=$((SKIP + 1))
      elif ! command -v eglinfo >/dev/null 2>&1; then
        echo "  => [SKIP] eglinfo not found in PATH"
        SKIP=$((SKIP + 1))
      else
        egl_out="$(run_timed 15 eglinfo -p wayland -B 2>&1)"
        egl_rc=$?
        printf '%s\n' "$egl_out" | head -n 40
        if [ "$egl_rc" -ne 0 ]; then
          echo "  => [FAIL] eglinfo exited with code $egl_rc"
          FAIL=$((FAIL + 1))
        elif printf '%s\n' "$egl_out" | grep -qi 'zink'; then
          echo "  => [PASS] Zink hardware-backed OpenGL/EGL active"
          PASS=$((PASS + 1))
        elif printf '%s\n' "$egl_out" | grep -qiE 'llvmpipe|softpipe'; then
          echo "  => [WARN] Software EGL renderer detected (llvmpipe/softpipe)"
          WARN=$((WARN + 1))
        else
          echo "  => [PASS] Wayland EGL initialized"
          PASS=$((PASS + 1))
        fi
      fi
      echo

      # Step 5: Wayland Vulkan cube (5s timeout)
      echo "[5/7] Wayland Vulkan cube (vkcube --wsi wayland, timeout 5s)"
      if [ -z "''${WAYLAND_DISPLAY:-}" ]; then
        echo "  => [SKIP] WAYLAND_DISPLAY is unset"
        SKIP=$((SKIP + 1))
      elif command -v vkcube-wayland >/dev/null 2>&1; then
        vkc_out="$(run_timed 5 vkcube-wayland 2>&1)"
        vkc_rc=$?
        [ -n "$vkc_out" ] && printf '%s\n' "$vkc_out" | head -n 20
        if [ "$vkc_rc" -eq 0 ] || [ "$vkc_rc" -eq 124 ] || [ "$vkc_rc" -eq 143 ]; then
          echo "  => [PASS] vkcube-wayland ran cleanly (rc=$vkc_rc)"
          PASS=$((PASS + 1))
        else
          echo "  => [FAIL] vkcube-wayland exited abnormally (rc=$vkc_rc)"
          FAIL=$((FAIL + 1))
        fi
      elif command -v vkcube >/dev/null 2>&1; then
        vkc_out="$(run_timed 5 vkcube --wsi wayland 2>&1)"
        vkc_rc=$?
        [ -n "$vkc_out" ] && printf '%s\n' "$vkc_out" | head -n 20
        if [ "$vkc_rc" -eq 0 ] || [ "$vkc_rc" -eq 124 ] || [ "$vkc_rc" -eq 143 ]; then
          echo "  => [PASS] vkcube --wsi wayland ran cleanly (rc=$vkc_rc)"
          PASS=$((PASS + 1))
        else
          echo "  => [FAIL] vkcube --wsi wayland exited abnormally (rc=$vkc_rc)"
          FAIL=$((FAIL + 1))
        fi
      else
        echo "  => [SKIP] vkcube-wayland / vkcube not found in PATH"
        SKIP=$((SKIP + 1))
      fi
      echo

      # Step 6: glmark2-wayland (20s timeout)
      echo "[6/7] Wayland OpenGL / Zink benchmark (glmark2-wayland, timeout 20s)"
      if [ -z "''${WAYLAND_DISPLAY:-}" ]; then
        echo "  => [SKIP] WAYLAND_DISPLAY is unset"
        SKIP=$((SKIP + 1))
      elif ! command -v glmark2-wayland >/dev/null 2>&1; then
        echo "  => [SKIP] glmark2-wayland not found in PATH"
        SKIP=$((SKIP + 1))
      else
        glm_out="$(run_timed 20 glmark2-wayland -b build:duration=3 2>&1)"
        glm_rc=$?
        printf '%s\n' "$glm_out" | tail -n 20
        if [ "$glm_rc" -eq 0 ] || [ "$glm_rc" -eq 124 ] || [ "$glm_rc" -eq 143 ]; then
          echo "  => [PASS] glmark2-wayland completed (rc=$glm_rc)"
          PASS=$((PASS + 1))
        else
          echo "  => [FAIL] glmark2-wayland failed (rc=$glm_rc)"
          FAIL=$((FAIL + 1))
        fi
      fi
      echo

      # Step 7: Firefox Wayland smoke launch (10s timeout, isolated temp profile)
      echo "[7/7] Firefox Wayland smoke launch (timeout 10s)"
      if [ -z "''${WAYLAND_DISPLAY:-}" ]; then
        echo "  => [SKIP] WAYLAND_DISPLAY is unset"
        SKIP=$((SKIP + 1))
      elif ! command -v firefox >/dev/null 2>&1; then
        echo "  => [SKIP] firefox not found in PATH"
        SKIP=$((SKIP + 1))
      else
        ff_prof="$(mktemp -d /tmp/oronix-smoke-ff.XXXXXX)"
        ff_out="$(run_timed 10 firefox --no-remote --new-instance --profile "$ff_prof" about:blank 2>&1)"
        ff_rc=$?
        rm -rf "$ff_prof"
        [ -n "$ff_out" ] && printf '%s\n' "$ff_out" | head -n 20
        if [ "$ff_rc" -eq 0 ] || [ "$ff_rc" -eq 124 ] || [ "$ff_rc" -eq 143 ]; then
          echo "  => [PASS] Firefox launched without crashing (rc=$ff_rc; visually verify no artifacts)"
          PASS=$((PASS + 1))
        else
          echo "  => [FAIL] Firefox exited abnormally (rc=$ff_rc)"
          FAIL=$((FAIL + 1))
        fi
      fi
      echo

      echo "=== Summary: PASS=$PASS WARN=$WARN FAIL=$FAIL SKIP=$SKIP ==="
      [ "$FAIL" -eq 0 ]
    }

    if [ "$REPORT" -eq 1 ]; then
      rc_file="$(mktemp /tmp/oronix-gpu-smoke.rc.XXXXXX)"
      (
        run_smoke
        printf '%s\n' "$?" > "$rc_file"
      ) 2>&1 | tee "$LOG_FILE"
      rc="$(cat "$rc_file" 2>/dev/null || echo 1)"
      rm -f "$rc_file"
      echo "Report written to: $LOG_FILE"
      exit "$rc"
    fi

    run_smoke
    ORONIX_GPU_SMOKE_EOF

    chmod +x "$out/bin/oronix-gpu-info" "$out/bin/oronix-gpu-smoke"
  ''
