{ pkgs, lib }:

let
  catalog = builtins.fromJSON (builtins.readFile ../../drivers/drivers.json);
  panvkFamily = (catalog.families or { }).panvk or { };
  mkGuestGpuDriver = import ../../lib/mk-guest-gpu-driver.nix;

  validLatest = lib.filterAttrs (
    _: entry:
    (entry ? guest)
    && entry.guest != null
    && ((entry.guest.url or "") != "")
    && ((entry.guest.sha256 or "") != "")
  ) (panvkFamily.latest or { });

  perVariantAttrs = lib.mapAttrsToList (
    variantName: entry:
    let
      guest = entry.guest;
      built = mkGuestGpuDriver {
        inherit pkgs lib variantName;
        family = "panvk";
        slug = entry.slug;
        tag = guest.tag or entry.tag;
        src = pkgs.fetchurl {
          url = guest.url;
          sha256 = guest.sha256;
        };
        homepage = "https://github.com/${panvkFamily.upstreamRepo or "zenithblue-oss/panvk-kbase-android"}";
      };
    in
    {
      "${entry.flakeAttr}" = built.driver;
      "${entry.openglDriverAttr}" = built.openglDriver;
    }
  ) validLatest;
in
lib.foldl' (acc: item: acc // item) { } perVariantAttrs
