{ pkgs, lib }:

let
  oronixGpuInfo = pkgs.writeShellScriptBin "oronix-gpu-info" ''
    vulkaninfo --summary || true
    echo
    eglinfo -p wayland -B
  '';
in
pkgs.symlinkJoin {
  name = "oronix-gpu-tools";
  paths = [ oronixGpuInfo ];
  meta = {
    description = "Oronix GPU Vulkan & EGL inspection helper scripts";
    platforms = lib.platforms.linux;
  };
}
