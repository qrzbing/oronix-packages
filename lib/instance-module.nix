{ lib, ... }:

let
  inherit (lib) mkOption types;

  envValueType = types.nullOr (
    types.oneOf [
      types.str
      types.int
      types.bool
    ]
  );

  defaultApplicationsMenuXml = ''
    <?xml version="1.0"?>
    <!DOCTYPE Menu PUBLIC "-//freedesktop//DTD Menu 1.0//EN"
     "http://www.freedesktop.org/standards/menu-spec/1.0/menu.dtd">
    <!-- Managed by Oronix -->
    <Menu>
      <Name>Applications</Name>
      <DefaultAppDirs/>
      <DefaultDirectoryDirs/>
      <DefaultMergeDirs/>
      <Menu>
        <Name>Development</Name>
        <Include><Category>Development</Category></Include>
      </Menu>
      <Menu>
        <Name>Games</Name>
        <Include><Category>Game</Category></Include>
      </Menu>
      <Menu>
        <Name>Graphics</Name>
        <Include><Category>Graphics</Category></Include>
      </Menu>
      <Menu>
        <Name>Internet</Name>
        <Include><Category>Network</Category></Include>
      </Menu>
      <Menu>
        <Name>Multimedia</Name>
        <Include>
          <Or>
            <Category>AudioVideo</Category>
            <Category>Audio</Category>
            <Category>Video</Category>
          </Or>
        </Include>
      </Menu>
      <Menu>
        <Name>Office</Name>
        <Include><Category>Office</Category></Include>
      </Menu>
      <Menu>
        <Name>System</Name>
        <Include><Category>System</Category></Include>
      </Menu>
      <Menu>
        <Name>Utilities</Name>
        <Include><Category>Utility</Category></Include>
      </Menu>
      <Menu>
        <Name>Other</Name>
        <OnlyUnallocated/>
        <Include><All/></Include>
      </Menu>
    </Menu>
  '';

  appSubmodule = types.submodule {
    options = {
      env = mkOption {
        type = types.attrsOf envValueType;
        default = { };
        description = "Per-app environment overrides (null explicitly unsets the variable).";
      };

      extraArgs = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Extra CLI arguments appended when launching this app.";
      };

      workDir = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = "Optional working directory to cd into before executing the app.";
      };

      preExec = mkOption {
        type = types.lines;
        default = "";
        description = "Optional POSIX shell snippet executed right before exec.";
      };
    };
  };
in
{
  options = {
    desktop = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Export Oronix desktop compatibility defaults in profile.d.";
      };

      gsettingsBackend = mkOption {
        type = types.nullOr types.str;
        default = "keyfile";
        description = "Default GSETTINGS_BACKEND (keyfile persists GTK settings without dconf-service).";
      };

      gtkA11y = mkOption {
        type = types.nullOr types.str;
        default = "none";
        description = "Default GTK_A11Y for GTK4 apps (none avoids missing AT-SPI bus warnings).";
      };

      disableAtSpi = mkOption {
        type = types.bool;
        default = true;
        description = "Default NO_AT_BRIDGE=1 for GTK3 apps when AT-SPI bus is not running.";
      };
    };

    env = mkOption {
      type = types.attrsOf envValueType;
      default = { };
      description = "Instance-wide user environment variables (null explicitly unsets the variable).";
    };

    shellInit = mkOption {
      type = types.lines;
      default = "";
      description = "Extra POSIX shell snippet sourced for login shells and app launches.";
    };

    xdg = {
      userDirs = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Idempotently seed ~/.config/user-dirs.dirs on first session when missing.";
        };

        createDirs = mkOption {
          type = types.bool;
          default = true;
          description = "Create missing XDG user directories under $HOME when seeding user-dirs.dirs.";
        };

        desktop = mkOption {
          type = types.str;
          default = "$HOME/Desktop";
          description = "XDG_DESKTOP_DIR value in user-dirs.dirs.";
        };

        documents = mkOption {
          type = types.str;
          default = "$HOME/Documents";
          description = "XDG_DOCUMENTS_DIR value in user-dirs.dirs.";
        };

        download = mkOption {
          type = types.str;
          default = "$HOME/Downloads";
          description = "XDG_DOWNLOAD_DIR value in user-dirs.dirs.";
        };

        music = mkOption {
          type = types.str;
          default = "$HOME/Music";
          description = "XDG_MUSIC_DIR value in user-dirs.dirs.";
        };

        pictures = mkOption {
          type = types.str;
          default = "$HOME/Pictures";
          description = "XDG_PICTURES_DIR value in user-dirs.dirs.";
        };

        publicShare = mkOption {
          type = types.str;
          default = "$HOME/Public";
          description = "XDG_PUBLICSHARE_DIR value in user-dirs.dirs.";
        };

        templates = mkOption {
          type = types.str;
          default = "$HOME/Templates";
          description = "XDG_TEMPLATES_DIR value in user-dirs.dirs.";
        };

        videos = mkOption {
          type = types.str;
          default = "$HOME/Videos";
          description = "XDG_VIDEOS_DIR value in user-dirs.dirs.";
        };
      };

      applicationsMenu = {
        enable = mkOption {
          type = types.bool;
          default = true;
          description = "Provide Freedesktop applications.menu under config/xdg/menus.";
        };

        xml = mkOption {
          type = types.str;
          default = defaultApplicationsMenuXml;
          description = "Freedesktop applications.menu XML content.";
        };
      };
    };

    fonts = {
      rejectAndroidSpecialty = mkOption {
        type = types.bool;
        default = true;
        description = "Reject Android clock/small-caps specialty fonts in fontconfig.";
      };

      enableOfficeFallbacks = mkOption {
        type = types.bool;
        default = true;
        description = "Add metric-compatible Office Latin font fallback aliases.";
      };

      extraConfig = mkOption {
        type = types.lines;
        default = "";
        description = "Extra XML snippets appended inside <fontconfig> of oronix-fonts.conf.";
      };
    };

    apps = mkOption {
      type = types.attrsOf appSubmodule;
      default = { };
      description = "Per-application runtime config keyed by command name (execBase) or .desktop key.";
    };

    runtime = {
      extraPackages = mkOption {
        type = types.listOf types.package;
        default = [ ];
        description = "Extra packages linked into the instance runtime buildEnv.";
      };

      extraNixLdLibs = mkOption {
        type = types.listOf types.package;
        default = [ ];
        description = "Extra library packages exposed via nix-ld for unpatched ELFs.";
      };
    };
  };
}
