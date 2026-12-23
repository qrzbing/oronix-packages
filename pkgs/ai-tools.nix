{ pkgs, lib }:

let
  oronixAiDevices = pkgs.writeShellScriptBin "oronix-ai-devices" ''
    llama-server --list-devices || true
    echo
    vulkaninfo --summary | head -n 30 || true
    echo
    echo "Run: llama-server -hf <org/repo-GGUF> --host 127.0.0.1 --port 8080"
  '';

  oronixLlamaWebui = pkgs.writeShellScriptBin "oronix-llama-webui" ''
    PORT="''${ORONIX_LLM_PORT:-8080}"
    echo "=== Vulkan AI Devices ==="
    llama-server --list-devices 2>&1 || true
    echo "=== Memory ==="
    grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null || true
    echo

    if [ "$#" -eq 0 ]; then
      if [ -n "''${ORONIX_LLM_MODEL:-}" ]; then
        set -- -m "$ORONIX_LLM_MODEL"
      else
        FOUND=""
        for d in "$HOME/models" "$HOME" /mnt/sdcard/Models /mnt/sdcard/Download; do
          [ -d "$d" ] || continue
          for f in "$d"/*.gguf "$d"/*/*.gguf; do
            [ -f "$f" ] || continue
            case "$f" in
              *[mM][mM][pP][rR][oO][jJ]*) continue ;;
            esac
            FOUND="$f"
            break 2
          done
        done
        if [ -n "$FOUND" ]; then
          echo "Using model: $FOUND"
          set -- -m "$FOUND"
        else
          echo "No .gguf model found in ~/models, ~, /mnt/sdcard/Models, or /mnt/sdcard/Download."
          printf "Enter .gguf path or HuggingFace -hf repo (e.g. org/repo-GGUF), or press Enter to exit: "
          IFS= read -r INP || exit 0
          [ -n "$INP" ] || exit 0
          case "$INP" in
            ~/*) set -- -m "$HOME/''${INP#~/}" ;;
            /*|./*|../*|*.gguf|*.GGUF) set -- -m "$INP" ;;
            -*)
              # Intentionally split user-supplied CLI flags.
              set -- $INP
              ;;
            */*) set -- -hf "$INP" ;;
            *) set -- -m "$INP" ;;
          esac
        fi
      fi
    fi

    echo "Starting llama-server on http://127.0.0.1:''${PORT} ..."
    llama-server --host 127.0.0.1 --port "''${PORT}" -ngl 99 "$@" &
    SRV_PID=$!
    trap 'kill "''${SRV_PID}" 2>/dev/null || true; wait "''${SRV_PID}" 2>/dev/null || true; exit 0' INT TERM

    i=0
    while [ "$i" -lt 120 ]; do
      kill -0 "''${SRV_PID}" 2>/dev/null || break
      if curl -fsS "http://127.0.0.1:''${PORT}/health" >/dev/null 2>&1; then
        echo "WebUI ready: http://127.0.0.1:''${PORT}"
        if command -v xdg-open >/dev/null 2>&1; then
          xdg-open "http://127.0.0.1:''${PORT}" >/dev/null 2>&1 &
        fi
        break
      fi
      sleep 1
      i=$((i + 1))
    done
    wait "''${SRV_PID}"
  '';
in
pkgs.symlinkJoin {
  name = "oronix-ai-tools";
  paths = [
    oronixAiDevices
    oronixLlamaWebui
  ];
  meta = {
    description = "Oronix Vulkan AI device inspector and llama.cpp WebUI launcher scripts";
    platforms = lib.platforms.linux;
  };
}
