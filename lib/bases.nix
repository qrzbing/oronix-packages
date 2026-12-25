{ pkgs, lib }:

let
  common = import ./common.nix { inherit lib; };

  userDirsTpl = common.renderUserDirsFile common.defaultUserDirs;
  profileXdgInit = common.renderProfileXdgInit common.defaultUserDirs;
  profileUserDropin = common.renderProfileUserDropin;

  desktopRuntime = pkgs.buildEnv {
    name = "oronix-runtime-desktop";
    paths = common.mkDesktopRuntimePackages { inherit pkgs; };
    postBuild = common.mkDesktopBuildToolsPostBuild pkgs;
  };

  desktopConfig =
    pkgs.runCommand "oronix-config-desktop"
      {
        profileBase = common.renderProfileBase {
          headerComment = "# Managed by Oronix (oronix-packages base profile: desktop)";
        };
        profileDesktop = common.renderProfileDesktop common.defaultDesktopConfig;
        inherit profileXdgInit profileUserDropin userDirsTpl;
        applicationsMenuXml = common.defaultApplicationsMenuXml;
        passAsFile = [
          "profileBase"
          "profileDesktop"
          "profileXdgInit"
          "profileUserDropin"
          "userDirsTpl"
          "applicationsMenuXml"
        ];
      }
      ''
        mkdir -p "$out/profile.d" "$out/templates" "$out/xdg/menus"
        cp "$profileBasePath" "$out/profile.d/10-oronix-base.sh"
        cp "$profileDesktopPath" "$out/profile.d/20-oronix-desktop.sh"
        cp "$profileXdgInitPath" "$out/profile.d/40-oronix-xdg-init.sh"
        cp "$profileUserDropinPath" "$out/profile.d/50-oronix-user-dropin.sh"
        cp "$userDirsTplPath" "$out/templates/user-dirs.dirs"
        cp "$applicationsMenuXmlPath" "$out/xdg/menus/applications.menu"
        chmod 644 "$out/profile.d/"*.sh "$out/templates/user-dirs.dirs" "$out/xdg/menus/applications.menu"
      '';

  desktopFontsConf = import ../pkgs/fonts-conf.nix { inherit pkgs; };

  desktopOpenglDriver = common.mkOpenglDriver pkgs;

  cliRuntime = pkgs.buildEnv {
    name = "oronix-runtime-cli";
    paths = common.mkCliRuntimePackages { inherit pkgs; };
  };

  cliConfig =
    pkgs.runCommand "oronix-config-cli"
      {
        profileBase = common.renderProfileBase {
          headerComment = "# Managed by Oronix (oronix-packages base profile: cli)";
        };
        inherit profileXdgInit profileUserDropin userDirsTpl;
        passAsFile = [
          "profileBase"
          "profileXdgInit"
          "profileUserDropin"
          "userDirsTpl"
        ];
      }
      ''
        mkdir -p "$out/profile.d" "$out/templates"
        cp "$profileBasePath" "$out/profile.d/10-oronix-base.sh"
        cp "$profileXdgInitPath" "$out/profile.d/40-oronix-xdg-init.sh"
        cp "$profileUserDropinPath" "$out/profile.d/50-oronix-user-dropin.sh"
        cp "$userDirsTplPath" "$out/templates/user-dirs.dirs"
        chmod 644 "$out/profile.d/"*.sh "$out/templates/user-dirs.dirs"
      '';
in
{
  desktop = {
    runtime = desktopRuntime;
    config = desktopConfig;
    fonts-conf = desktopFontsConf;
    opengl-driver = desktopOpenglDriver;
  };

  cli = {
    runtime = cliRuntime;
    config = cliConfig;
  };
}
