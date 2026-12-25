{ pkgs, lib }:

let
  wmNiriSrc = lib.cleanSourceWith {
    src = ./.;
    name = "oronix-wm-niri-src";
    filter =
      path: type:
      let
        base = baseNameOf path;
      in
      type == "regular"
      && builtins.elem base [
        "Makefile"
        "oronix_wm_niri.c"
        "oronix_wm_proto.h"
        "test_niri.c"
        "oronix-wm-niri.desktop"
        "oronix-wm-niri.svg"
      ];
  };
in
pkgs.stdenv.mkDerivation {
  pname = "oronix-wm-niri";
  version = "0.1.0";
  src = wmNiriSrc;

  makeFlags = [ "CC=${pkgs.stdenv.cc.targetPrefix}cc" ];

  doCheck = true;
  checkTarget = "test";

  installPhase = ''
    runHook preInstall
    make install PREFIX="$out"
    runHook postInstall
  '';

  meta = {
    description = "Minimal Niri-inspired horizontal scrolling desktop WM for Oronix (oronix-wm-v1)";
    license = lib.licenses.mit;
    platforms = [
      "aarch64-linux"
      "x86_64-linux"
    ];
    mainProgram = "oronix-wm-niri";
  };
}
