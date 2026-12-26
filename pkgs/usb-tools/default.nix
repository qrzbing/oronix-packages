# Vendored pure-C11 Linux USB tools for Oronix UsbBridge.
#
# Upstream source of truth: Era-Nova/oronix-usbbridge (cli/)
#   https://github.com/Era-Nova/oronix-usbbridge/tree/main/cli
#
# Kept vendored under ./src so Nix evaluation and builds remain 100% pure and
# hermetic without impure network fetches. To sync from a local checkout:
#   cp "$USBBRIDGE_DIR"/cli/{Makefile,jx_vusb_proto.h,oronix-usb.c,oronix-usb-serial.c,oronix-usb-flash.c,test_oronix_usb.c,test_oronix_usb_serial.c,test_oronix_usb_flash.c} pkgs/usb-tools/src/
#   ORONIX_USBBRIDGE_DIR="$USBBRIDGE_DIR" python3 -m unittest tests/test_usb_tools.py -v
{ pkgs, lib }:

let
  usbToolsSrc = lib.cleanSourceWith {
    src = ./src;
    name = "oronix-usb-tools-src";
    filter =
      path: type:
      let
        base = baseNameOf path;
      in
      type == "regular"
      && builtins.elem base [
        "Makefile"
        "jx_vusb_proto.h"
        "oronix-usb.c"
        "oronix-usb-serial.c"
        "oronix-usb-flash.c"
        "test_oronix_usb.c"
        "test_oronix_usb_serial.c"
        "test_oronix_usb_flash.c"
      ];
  };
in
pkgs.stdenv.mkDerivation {
  pname = "oronix-usb-tools";
  version = "1.0.0";
  src = usbToolsSrc;

  makeFlags = [ "CC=${pkgs.stdenv.cc.targetPrefix}cc" ];

  # Run all 3 C unit test suites natively; automatically skipped when cross-compiling.
  doCheck = pkgs.stdenv.buildPlatform.canExecute pkgs.stdenv.hostPlatform;
  checkTarget = "test";

  installPhase = ''
    runHook preInstall
    install -Dm755 oronix-usb "$out/bin/oronix-usb"
    install -Dm755 oronix-usb-serial "$out/bin/oronix-usb-serial"
    install -Dm755 oronix-usb-flash "$out/bin/oronix-usb-flash"
    runHook postInstall
  '';

  meta = {
    description = "Standalone pure-C11 USB CLI tools for Oronix UsbBridge (oronix-usb, oronix-usb-serial, oronix-usb-flash)";
    homepage = "https://github.com/Era-Nova/oronix-usbbridge";
    license = lib.licenses.gpl3Plus;
    platforms = lib.platforms.linux;
    mainProgram = "oronix-usb";
  };
}
