{ pkgs, lib }:

let
  doctorSrc = lib.cleanSourceWith {
    src = ./src/oronix_doctor;
    name = "oronix-doctor-src";
    filter =
      path: type:
      let
        base = baseNameOf path;
      in
      !(type == "directory" && base == "__pycache__")
      && !(lib.hasSuffix ".pyc" base)
      && !(lib.hasSuffix ".pyo" base);
  };
in
pkgs.runCommand "oronix-doctor"
  {
    meta = {
      description = "Oronix system diagnostics, GPU & compatibility probes, and error reporting guide";
      platforms = [
        "aarch64-linux"
        "x86_64-linux"
      ];
      mainProgram = "oronix-doctor";
    };
  }
  ''
    mkdir -p "$out/bin" "$out/share/oronix-doctor" "$out/share/applications" "$out/share/icons/hicolor/scalable/apps"

    cp -r "${doctorSrc}" "$out/share/oronix-doctor/oronix_doctor"

    cat > "$out/bin/oronix-doctor" <<EOF
    #!/bin/sh
    export PYTHONPATH="$out/share/oronix-doctor\''${PYTHONPATH:+:\$PYTHONPATH}"
    export ORONIX_DOCTOR_LIBVULKAN="${pkgs.vulkan-loader}/lib/libvulkan.so.1"
    export ORONIX_DOCTOR_LIBEGL="${pkgs.libglvnd}/lib/libEGL.so.1"
    exec ${pkgs.python3}/bin/python3 -m oronix_doctor "\$@"
    EOF
    chmod +x "$out/bin/oronix-doctor"

    cat > "$out/share/applications/oronix-doctor.desktop" <<'EOF'
    [Desktop Entry]
    Type=Application
    Name=Oronix Doctor
    Name[zh_CN]=Oronix 系统体检
    Comment=System diagnostics, GPU & compatibility probes, and error reporting guide
    Comment[zh_CN]=系统状态体检、GPU 与兼容性探针及故障上报指引
    Exec=oronix-doctor
    Icon=oronix-doctor
    Terminal=true
    Categories=System;Utility;
    EOF

    cp "${./oronix-doctor.svg}" "$out/share/icons/hicolor/scalable/apps/oronix-doctor.svg"
  ''
