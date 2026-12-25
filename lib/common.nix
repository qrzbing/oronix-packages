{ lib }:

let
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

  defaultDesktopConfig = {
    enable = true;
    gsettingsBackend = "keyfile";
    gtkA11y = "none";
    disableAtSpi = true;
  };

  defaultUserDirs = {
    enable = true;
    createDirs = true;
    desktop = "$HOME/Desktop";
    documents = "$HOME/Documents";
    download = "$HOME/Downloads";
    music = "$HOME/Music";
    pictures = "$HOME/Pictures";
    publicShare = "$HOME/Public";
    templates = "$HOME/Templates";
    videos = "$HOME/Videos";
  };

  escapeUserDirsValue =
    raw:
    if builtins.match ".*[\r\n\"`\\\\].*" raw != null then
      throw "oronix: invalid xdg.userDirs path '${raw}' (must not contain quotes, backslashes, or newlines)"
    else
      raw;

  renderUserDirsFile =
    ud:
    ''
      # Managed by Oronix (edit freely; never overwritten once created)
      XDG_DESKTOP_DIR="${escapeUserDirsValue ud.desktop}"
      XDG_DOWNLOAD_DIR="${escapeUserDirsValue ud.download}"
      XDG_TEMPLATES_DIR="${escapeUserDirsValue ud.templates}"
      XDG_PUBLICSHARE_DIR="${escapeUserDirsValue ud.publicShare}"
      XDG_DOCUMENTS_DIR="${escapeUserDirsValue ud.documents}"
      XDG_MUSIC_DIR="${escapeUserDirsValue ud.music}"
      XDG_PICTURES_DIR="${escapeUserDirsValue ud.pictures}"
      XDG_VIDEOS_DIR="${escapeUserDirsValue ud.videos}"
    '';

  renderUserDirsCreateCmds =
    ud:
    let
      dirs = [
        ud.desktop
        ud.download
        ud.templates
        ud.publicShare
        ud.documents
        ud.music
        ud.pictures
        ud.videos
      ];
      # Expand leading $HOME/ safely in POSIX sh without arbitrary command expansion.
      homeRel =
        d:
        if lib.hasPrefix "$HOME/" d then
          let
            rel = lib.removePrefix "$HOME/" d;
          in
          if rel != "" && builtins.match ".*[$`\"\\\\\r\n].*" rel == null then
            "\"$HOME\"/${lib.escapeShellArg rel}"
          else
            null
        else
          null;
      targets = builtins.filter (x: x != null) (map homeRel dirs);
    in
    if targets == [ ] then "" else "mkdir -p ${lib.concatStringsSep " " targets} 2>/dev/null || true";

  renderProfileBase =
    {
      headerComment ? "# Managed by Oronix",
    }:
    ''
      ${headerComment}
      export NIX_REMOTE=
      export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
      export NIX_SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
      export GC_NPROCS="''${GC_NPROCS:-$(nproc 2>/dev/null || echo 1)}"
      _oronix_rt="''${ORONIX_RUNTIME_DIR:-/root/.local/state/oronix/runtime}"
      _oronix_cfg="''${ORONIX_CONFIG_DIR:-/root/.local/state/oronix/config}"
      if [ -d "$_oronix_cfg/bin" ]; then
        case ":''${PATH:-}:" in
          *:"$_oronix_cfg/bin":*) ;;
          *) export PATH="$_oronix_cfg/bin:''${PATH:-/usr/bin:/bin}" ;;
        esac
      fi
      case ":''${PATH:-}:" in
        *:"$_oronix_rt/bin":*) ;;
        *) export PATH="$_oronix_rt/bin:''${PATH:-/usr/bin:/bin}" ;;
      esac
      case ":''${PATH:-}:" in
        *:/root/.nix-profile/bin:*) ;;
        *) export PATH="/root/.nix-profile/bin:/nix/var/nix/profiles/default/bin:''${PATH:-/usr/bin:/bin}" ;;
      esac
      case ":''${XDG_DATA_DIRS:-}:" in
        *:/root/.local/share:*) ;;
        *)
          _oronix_np_share=/root/.nix-profile/share
          if _oronix_np_real="$(readlink -f /root/.nix-profile 2>/dev/null)" && [ -n "$_oronix_np_real" ]; then
            _oronix_np_share="''${_oronix_np_real}/share"
          fi
          export XDG_DATA_DIRS="/root/.local/share:''${_oronix_np_share}:''${_oronix_rt}/share:/nix/var/nix/profiles/default/share:/usr/local/share:/usr/share''${XDG_DATA_DIRS:+:$XDG_DATA_DIRS}"
          unset _oronix_np_share _oronix_np_real
          ;;
      esac
      for _oronix_cd in /root/.nix-profile/etc/xdg "$_oronix_rt/etc/xdg" /nix/var/nix/profiles/default/etc/xdg /etc/xdg; do
        case ":''${XDG_CONFIG_DIRS:-}:" in
          *:"$_oronix_cd":*) ;;
          *) export XDG_CONFIG_DIRS="''${XDG_CONFIG_DIRS:+$XDG_CONFIG_DIRS:}$_oronix_cd" ;;
        esac
      done
      if [ -d "$_oronix_cfg/xdg" ]; then
        case ":''${XDG_CONFIG_DIRS:-}:" in
          *:"$_oronix_cfg/xdg":*) ;;
          *) export XDG_CONFIG_DIRS="''${XDG_CONFIG_DIRS:+$XDG_CONFIG_DIRS:}$_oronix_cfg/xdg" ;;
        esac
      fi
      unset _oronix_cd
      if [ -n "''${HOME:-}" ] && [ "$HOME" != /root ]; then
        case ":''${PATH:-}:" in
          *:"$HOME/.local/bin":*) ;;
          *) export PATH="$HOME/.local/bin:''${PATH:-/usr/bin:/bin}" ;;
        esac
        case ":''${XDG_DATA_DIRS:-}:" in
          *:"$HOME/.local/share":*) ;;
          *) export XDG_DATA_DIRS="$HOME/.local/share''${XDG_DATA_DIRS:+:$XDG_DATA_DIRS}" ;;
        esac
      fi
      for _oronix_gs in /root/.nix-profile/share/gsettings-schemas/*/glib-2.0/schemas "$_oronix_rt"/share/gsettings-schemas/*/glib-2.0/schemas; do
        if [ -d "$_oronix_gs" ]; then
          _oronix_gd="''${_oronix_gs%/glib-2.0/schemas}"
          case ":''${XDG_DATA_DIRS:-}:" in
            *:"$_oronix_gd":*) ;;
            *) export XDG_DATA_DIRS="$_oronix_gd''${XDG_DATA_DIRS:+:$XDG_DATA_DIRS}" ;;
          esac
        fi
      done
      unset _oronix_gs _oronix_gd
      if [ -z "''${FONTCONFIG_FILE:-}" ]; then
        if [ -n "''${HOME:-}" ] && [ -r "$HOME/.local/state/oronix/fonts.conf" ]; then
          export FONTCONFIG_FILE="$HOME/.local/state/oronix/fonts.conf"
        elif [ -r /root/.local/state/oronix/fonts.conf ]; then
          export FONTCONFIG_FILE=/root/.local/state/oronix/fonts.conf
        elif [ -r /etc/fonts/oronix-fonts.conf ]; then
          export FONTCONFIG_FILE=/etc/fonts/oronix-fonts.conf
        fi
      fi
      if [ -z "''${LOCALE_ARCHIVE:-}" ]; then
        if [ -r /root/.nix-profile/lib/locale/locale-archive ]; then
          export LOCALE_ARCHIVE=/root/.nix-profile/lib/locale/locale-archive
        elif [ -r "$_oronix_rt/lib/locale/locale-archive" ]; then
          export LOCALE_ARCHIVE="$_oronix_rt/lib/locale/locale-archive"
        fi
      fi
      if [ -x /root/.nix-profile/bin/bash ]; then
        export SHELL=/root/.nix-profile/bin/bash
      elif [ -x "$_oronix_rt/bin/bash" ]; then
        export SHELL="$_oronix_rt/bin/bash"
      fi
      if [ -r "$_oronix_rt/share/nix-ld/lib/ld.so" ]; then
        export NIX_LD="''${NIX_LD:-$_oronix_rt/share/nix-ld/lib/ld.so}"
        export NIX_LD_LIBRARY_PATH="''${NIX_LD_LIBRARY_PATH:-$_oronix_rt/share/nix-ld/lib}"
      fi
      unset _oronix_rt _oronix_cfg
    '';

  renderProfileDesktop =
    desktopCfg:
    if !desktopCfg.enable then
      "# Oronix desktop defaults disabled via local.nix\n"
    else
      lib.concatStringsSep "\n" (
        builtins.filter (s: s != "") [
          "# Managed by Oronix (desktop defaults; override via /etc/oronix/instance-env.sh or ~/.config/oronix/profile.sh)"
          (lib.optionalString (desktopCfg.gsettingsBackend != null && desktopCfg.gsettingsBackend != "")
            "if [ -z \"\${GSETTINGS_BACKEND:-}\" ]; then export GSETTINGS_BACKEND=${lib.escapeShellArg desktopCfg.gsettingsBackend}; fi")
          (lib.optionalString (desktopCfg.gtkA11y != null && desktopCfg.gtkA11y != "")
            "if [ -z \"\${GTK_A11Y:-}\" ]; then export GTK_A11Y=${lib.escapeShellArg desktopCfg.gtkA11y}; fi")
          (lib.optionalString desktopCfg.disableAtSpi
            "export NO_AT_BRIDGE=\"\${NO_AT_BRIDGE:-1}\"")
          "export SDL_JOYSTICK_DISABLE_UDEV=\"\${SDL_JOYSTICK_DISABLE_UDEV:-1}\""
          "export SDL_HINT_HIDAPI_LIBUSB=\"\${SDL_HINT_HIDAPI_LIBUSB:-0}\""
          "export APPIMAGE_EXTRACT_AND_RUN=\"\${APPIMAGE_EXTRACT_AND_RUN:-1}\""
          "if [ -n \"\${PULSE_SERVER:-}\" ]; then export ALSOFT_DRIVERS=\"\${ALSOFT_DRIVERS:-pulse,null}\"; fi"
          "if [ -n \"\${DISPLAY:-}\" ]; then export _JAVA_AWT_WM_NONREPARENTING=\"\${_JAVA_AWT_WM_NONREPARENTING:-1}\"; fi"
        ]
      )
      + "\n";

  renderProfileXdgInit =
    ud:
    if !ud.enable then
      "# XDG user-dirs initialization disabled via local.nix\n"
    else
      let
        createCmd = if ud.createDirs then renderUserDirsCreateCmds ud else "";
      in
      ''
        # Managed by Oronix: idempotently seed ~/.config/user-dirs.dirs on first run (never overwrites user edits)
        if [ -n "''${HOME:-}" ] && [ -d "$HOME" ] && [ -w "$HOME" ]; then
          _oronix_xdg_cfg="''${XDG_CONFIG_HOME:-$HOME/.config}"
          if [ ! -e "$_oronix_xdg_cfg/user-dirs.dirs" ]; then
            _oronix_xdg_tpl="''${ORONIX_CONFIG_DIR:-/root/.local/state/oronix/config}/templates/user-dirs.dirs"
            if [ -r "$_oronix_xdg_tpl" ]; then
              mkdir -p "$_oronix_xdg_cfg" 2>/dev/null || true
              if [ -w "$_oronix_xdg_cfg" ] && cp "$_oronix_xdg_tpl" "$_oronix_xdg_cfg/user-dirs.dirs" 2>/dev/null; then
                chmod 644 "$_oronix_xdg_cfg/user-dirs.dirs" 2>/dev/null || true
              fi
            fi
            ${createCmd}
            unset _oronix_xdg_tpl
          fi
          unset _oronix_xdg_cfg
        fi
      '';

  renderProfileUserDropin = ''
    # Managed by Oronix (instance-wide UI extraEnv & per-user zero-rebuild drop-in)
    _oronix_inst_env="''${ORONIX_INSTANCE_ENV_FILE:-/etc/oronix/instance-env.sh}"
    if [ -f "$_oronix_inst_env" ] && [ -r "$_oronix_inst_env" ]; then
      . "$_oronix_inst_env"
    fi
    unset _oronix_inst_env
    if [ -n "''${HOME:-}" ]; then
      _oronix_user_prof="''${XDG_CONFIG_HOME:-$HOME/.config}/oronix/profile.sh"
      if [ -f "$_oronix_user_prof" ] && [ -r "$_oronix_user_prof" ]; then
        . "$_oronix_user_prof"
      fi
      unset _oronix_user_prof
    fi
  '';

  # Common shared libs exposed via nix-ld for unpatched ELFs (IDE extensions, uv/bun, wheels).
  mkNixLdLibraries =
    {
      pkgs,
      extraLibs ? [ ],
    }:
    pkgs.buildEnv {
      name = "oronix-nix-ld-libraries";
      pathsToLink = [ "/lib" ];
      extraPrefix = "/share/nix-ld";
      ignoreCollisions = true;
      paths = map lib.getLib (
        (with pkgs; [
          stdenv.cc.cc
          zlib
          zstd
          openssl
          curl
          expat
          attr
          libssh
          bzip2
          libxml2
          acl
          libsodium
          util-linux
          xz
          systemdLibs
          libffi
          icu
          sqlite
        ])
        ++ extraLibs
      );
      postBuild = ''
        mkdir -p "$out/share/nix-ld/lib"
        ln -sfn ${pkgs.stdenv.cc.bintools.dynamicLinker} "$out/share/nix-ld/lib/ld.so"
      '';
    };

  # Extract only the PulseAudio ALSA modules so runtime does not pin ffmpeg/jack from full alsa-plugins.
  mkAlsaPulsePlugin =
    pkgs:
    pkgs.runCommand "oronix-alsa-pulse" { } ''
      mkdir -p "$out/lib/alsa-lib"
      cp ${pkgs.alsa-plugins}/lib/alsa-lib/libasound_module_*_pulse.so "$out/lib/alsa-lib/"
    '';

  mkOpenglDriver =
    pkgs:
    pkgs.buildEnv {
      name = "oronix-opengl-driver";
      paths = [ pkgs.mesa ];
      pathsToLink = [
        "/lib"
        "/share/glvnd"
        "/share/vulkan"
        "/share/drirc.d"
      ];
    };

  mkCliRuntimePackages =
    {
      pkgs,
      extraNixLdLibs ? [ ],
    }:
    let
      nix-ld-libraries = mkNixLdLibraries {
        inherit pkgs;
        extraLibs = extraNixLdLibs;
      };
    in
    with pkgs;
    [
      bashInteractive
      glibc.bin
      glibcLocales
      tzdata.out
      unzip
      patchelf
      nix-ld
      nix-ld-libraries
    ];

  # GC-root Nix offline repackaging hooks inside desktop runtime without nix-support/ buildEnv collisions.
  mkDesktopBuildToolsPostBuild =
    pkgs:
    ''
      mkdir -p "$out/share/oronix-build-tools"
      ln -sfn ${pkgs.autoPatchelfHook} "$out/share/oronix-build-tools/auto-patchelf-hook"
      ln -sfn ${pkgs.stdenvNoCC} "$out/share/oronix-build-tools/stdenv-no-cc"
    '';

  mkDesktopRuntimePackages =
    {
      pkgs,
      extraNixLdLibs ? [ ],
    }:
    let
      # Runtime shared libraries required by host-managed prebuilt Linux Vulkan ICDs
      # (Turnip/PanVK) when patched to RUNPATH /run/nix-ld/lib:/run/opengl-driver/lib.
      gpuIcdLibs = with pkgs; [
        libdrm
        wayland
        libxcb
        libx11
        libxshmfence
        spirv-tools
      ];
      nix-ld-libraries = mkNixLdLibraries {
        inherit pkgs;
        extraLibs = gpuIcdLibs ++ extraNixLdLibs;
      };
      alsa-pulse-plugin = mkAlsaPulsePlugin pkgs;
    in
    with pkgs;
    [
      bashInteractive
      dbus
      xwayland
      xwayland-satellite
      fontconfig
      # Lightweight metric-compatible Office Latin fonts (~7 MiB total, zero extra runtime deps).
      carlito
      caladea
      liberation_ttf
      glibc.bin
      glibcLocales
      tzdata.out
      unzip
      patchelf
      auto-patchelf
      xdg-utils
      gsettings-desktop-schemas
      hicolor-icon-theme
      adwaita-icon-theme
      alsa-pulse-plugin
      nix-ld
      nix-ld-libraries
    ];
in
{
  inherit
    defaultApplicationsMenuXml
    defaultDesktopConfig
    defaultUserDirs
    escapeUserDirsValue
    renderUserDirsFile
    renderUserDirsCreateCmds
    renderProfileBase
    renderProfileDesktop
    renderProfileXdgInit
    renderProfileUserDropin
    mkNixLdLibraries
    mkAlsaPulsePlugin
    mkOpenglDriver
    mkCliRuntimePackages
    mkDesktopRuntimePackages
    mkDesktopBuildToolsPostBuild
    ;
}
