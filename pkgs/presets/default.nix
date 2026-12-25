{
  pkgs,
  lib,
  system,
  doctor,
  gpu-tools,
  ai-tools,
  wm-niri,
  box64-wine ? null,
  steam-arm64 ? null,
}:

let
  commonPlatforms = [
    "aarch64-linux"
    "x86_64-linux"
  ];
in
{
  preset-starter = pkgs.buildEnv {
    name = "oronix-preset-starter";
    ignoreCollisions = true;
    paths = with pkgs; [
      kitty
      fastfetch
      htop
      pdfarranger
      gnome-text-editor
      zenity
      vulkan-tools
      doctor
      wm-niri
    ];
    meta = {
      description = "Oronix Starter Desktop preset (Kitty, PDF Arranger, GNOME Text Editor, zenity, fastfetch, htop, vulkan-tools, oronix-doctor, oronix-wm-niri)";
      platforms = commonPlatforms;
    };
  };

  preset-niri = pkgs.buildEnv {
    name = "oronix-preset-niri";
    ignoreCollisions = true;
    paths = with pkgs; [
      wm-niri
      foot
      zenity
      wl-clipboard
    ];
    meta = {
      description = "Oronix Niri Desktop preset (oronix-wm-niri horizontal scrolling WM, Foot terminal, zenity, wl-clipboard)";
      platforms = commonPlatforms;
    };
  };

  preset-kde = pkgs.buildEnv {
    name = "oronix-preset-kde";
    ignoreCollisions = true;
    paths = with pkgs; [
      kdePackages.dolphin
      kdePackages.kdialog
      kdePackages.kde-cli-tools
      shared-mime-info
      kdePackages.kio-extras
      kdePackages.breeze-icons
    ];
    meta = {
      description = "Oronix KDE File Manager Suite preset (Dolphin, kdialog, KIO plugins, MIME database, Breeze icons)";
      platforms = commonPlatforms;
    };
  };

  preset-gpu-benchmark = pkgs.buildEnv {
    name = "oronix-preset-gpu-benchmark";
    ignoreCollisions = true;
    paths = with pkgs; [
      vkmark
      glmark2
      mesa-demos
      vulkan-tools
      gpu-tools
      doctor
    ];
    meta = {
      description = "Oronix GPU Benchmark Demo preset (vkmark, glmark2, mesa-demos, vulkan-tools, oronix-gpu-info, oronix-doctor)";
      platforms = commonPlatforms;
    };
  };

  preset-creative = pkgs.buildEnv {
    name = "oronix-preset-creative";
    ignoreCollisions = true;
    paths = with pkgs; [
      blender
      krita
      kdePackages.breeze-icons
    ];
    meta = {
      description = "Oronix Blender + Krita Creative Suite preset";
      platforms = commonPlatforms;
    };
  };

  preset-dev = pkgs.buildEnv {
    name = "oronix-preset-dev";
    ignoreCollisions = true;
    paths = with pkgs; [
      vscodium
      zed-editor
      git
      ripgrep
      fd
      foot
      zenity
    ];
    meta = {
      description = "Oronix VSCodium + Zed Dev Workspace preset (with zenity native file dialogs)";
      platforms = commonPlatforms;
    };
  };

  preset-vulkan-ai = pkgs.buildEnv {
    name = "oronix-preset-vulkan-ai";
    ignoreCollisions = true;
    paths = with pkgs; [
      llama-cpp-vulkan
      vulkan-tools
      curl
      ai-tools
    ];
    meta = {
      description = "Oronix Local Vulkan AI preset (llama.cpp Vulkan, vulkan-tools, curl, oronix-ai-devices, oronix-llama-webui)";
      platforms = commonPlatforms;
    };
  };

  preset-office-fonts = pkgs.buildEnv {
    name = "oronix-preset-office-fonts";
    ignoreCollisions = true;
    paths = with pkgs; [
      carlito
      caladea
      liberation_ttf
      dejavu_fonts
    ];
    meta = {
      description = "Oronix metric-compatible Office Latin fonts bundle (Carlito, Caladea, Liberation, DejaVu)";
      platforms = commonPlatforms;
    };
  };

  preset-cli = pkgs.buildEnv {
    name = "oronix-preset-cli";
    ignoreCollisions = true;
    paths = with pkgs; [
      git
      ripgrep
      fd
      htop
      fastfetch
      curl
      tmux
      vim
    ];
    meta = {
      description = "Oronix CLI workspace preset (git, ripgrep, fd, htop, fastfetch, curl, tmux, vim)";
      platforms = commonPlatforms;
    };
  };
}
// lib.optionalAttrs (system == "aarch64-linux") {
  preset-box64-wine = pkgs.buildEnv {
    name = "oronix-preset-box64-wine";
    ignoreCollisions = true;
    paths = [
      box64-wine
      pkgs.dejavu_fonts
    ];
    meta = {
      description = "Oronix Windows Apps (Box64 + Wine + DXVK) preset for ARM64";
      platforms = [ "aarch64-linux" ];
    };
  };

  preset-steam-arm64 = pkgs.buildEnv {
    name = "oronix-preset-steam-arm64";
    ignoreCollisions = true;
    paths = [
      steam-arm64
      pkgs.dejavu_fonts
    ];
    meta = {
      description = "Experimental Oronix Native ARM64 Steam & SteamCMD preset";
      platforms = [ "aarch64-linux" ];
    };
  };
}
