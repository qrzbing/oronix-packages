# oronix-packages

Official external Nix Flake and static metadata catalog for **[Oronix](https://github.com/Era-Nova/oronix)** (rootless Linux GUI runtime on Android).

Oronix 官方外部 Nix Flake 与静态元数据目录仓库，提供零编译移动端软件包、预构建 Turnip（高通 Adreno）/ PanVK-kbase（Mali）Vulkan 驱动与官方实例预设。

---

## Architecture / 仓库结构

- **Zero C compilation on mobile / 移动端零 C 编译**: Heavy upstream packages come straight from `cache.nixos.org`; Turnip and PanVK-kbase derivations wrap prebuilt ARM64 glibc releases with `stdenvNoCC + autoPatchelfHook + unzip` (`patchelf` normalizes `libSPIRV-Tools-shared.so` for PanVK).
- **Single source of truth / 单一事实来源**:
  - `drivers/drivers.json` — Daily-updated static GPU driver catalog (`schemaVersion: 1`, backward-compatible top-level Turnip catalog from `The412Banner/Banners-Turnip` plus `families.panvk` from `zenithblue-oss/panvk-kbase-android`, SHA-256 digests, variant fallback orders, and multi-vendor `deviceRules` including `unsupportedRules` & `familyRules`). `pkgs/turnip/default.nix` and `pkgs/panvk/default.nix` read this file directly.
  - `templates/index.json` — Static catalog of official Oronix instance presets with bilingual (`en` / `zh-CN`) metadata, `baseProfile` (`desktop` | `cli`), portable instance settings, and thin CLI launchers.
  - `compat/app-recipes.json` — Externalized app compatibility recipe mappings (`firefox`, `electron`, `vscode`, `zed`, `x11`, `wine`), `paseoApps`, and schema-validated `appEnvDefaults`.
  - `store/index.json` & `store/featured.json` — Prebuilt lightweight flake package index (`NixStoreLogic.trimPackagesJson` compatible) and curated bilingual store showcase catalog.
  - `pkgs/` — Modular Nix derivations exported via `packages`, `overlays.default`, and `checks`.
  - `lib/` — Shared base profile builders exported via `legacyPackages.<system>.bases.{desktop,cli}` plus the declarative per-instance builder `lib.mkInstance`.

## Exported Packages / 导出包列表

### Cross-platform (`aarch64-linux`, `x86_64-linux`)

| Attribute | Description / 说明 |
| --- | --- |
| `fonts-conf` | Oronix fontconfig XML (Android font filtering, Office metric fallbacks, Latin + CJK SC priority) |
| `doctor` | `oronix-doctor` zero-compile system diagnostics, GPU & compatibility probes, and local WebUI |
| `gpu-tools` | `oronix-gpu-info` Vulkan & Wayland EGL inspection script + `oronix-gpu-smoke` 7-step GPU smoke check (`--report`) |
| `ai-tools` | `oronix-ai-devices` & `oronix-llama-webui` local Vulkan AI helper scripts |
| `wm-niri` | `oronix-wm-niri` minimal Niri-inspired horizontal scrolling external desktop WM (`oronix-wm-v1`, `X-Oronix-Desktop-WM=true`) |
| `usb-tools` | `oronix-usb-tools` zero-dependency C11 USB CLI suite for Oronix UsbBridge (`oronix-usb`, `oronix-usb-serial`, `oronix-usb-flash`) |
| `preset-starter` | `kitty`, `fastfetch`, `htop`, `pdfarranger`, `gnome-text-editor`, `zenity`, `vulkan-tools`, `doctor`, `wm-niri` |
| `preset-niri` | Minimal horizontal scrolling desktop workbench (`wm-niri`, `foot`, `zenity`, `wl-clipboard`) |
| `preset-kde` | Dolphin, `kdialog`, `kde-cli-tools`, `shared-mime-info`, `kio-extras`, `breeze-icons` |
| `preset-gpu-benchmark` | `vkmark`, `glmark2`, `mesa-demos`, `vulkan-tools`, `gpu-tools` |
| `preset-creative` | `blender`, `krita`, `breeze-icons` |
| `preset-dev` | `vscodium`, `zed-editor`, `git`, `ripgrep`, `fd`, `foot`, `zenity` |
| `preset-vulkan-ai` | `llama-cpp-vulkan`, `vulkan-tools`, `curl`, `ai-tools` |
| `preset-office-fonts` | `carlito`, `caladea`, `liberation_ttf`, `dejavu_fonts` |
| `preset-cli` | Lightweight CLI workspace bundle (`git`, `ripgrep`, `fd`, `htop`, `fastfetch`, `curl`, `tmux`, `vim`) |

### Managed Base Profiles (`legacyPackages.<system>.bases`) / 基础运行时配置

Exported under `legacyPackages.<system>.bases` (keeping `store/index.json` focused on user-installable packages while supporting `nix build github:Era-Nova/oronix-packages#bases.<profile>.<output>`):

| Attribute | Outputs / 导出内容 | Description / 说明 |
| --- | --- | --- |
| `bases.desktop` | `runtime` (`oronix-runtime-desktop`), `config` (`oronix-config-desktop`), `fonts-conf` (`oronix-fonts.conf`), `opengl-driver` (`oronix-opengl-driver`) | Full GUI runtime (Xwayland, DBus, fontconfig, Office Latin fonts, GTK schemas/icons, ALSA Pulse, nix-ld) and `profile.d` scripts including desktop defaults, XDG init, and `/etc/oronix/instance-env.sh` + `~/.config/oronix/profile.sh` drop-ins |
| `bases.cli` | `runtime` (`oronix-runtime-cli`), `config` (`oronix-config-cli`) | Lightweight headless CLI runtime (`bashInteractive`, glibc locales, tzdata, `nix-ld`) and `profile.d` scripts without Xwayland, fonts, desktop env defaults, or OpenGL driver overhead |

### ARM64 only (`aarch64-linux`)

| Attribute | Description / 说明 |
| --- | --- |
| `box64-wine` | RPATH-patched Box64 + x86_64 Wine WoW64 (`winewayland.drv`) + DXVK (64/32-bit) + `oronix-box64`, `oronix-wine`, `oronix-dxvk-setup`, `oronix-wine-run`, `oronix-wine-dxvk`, and CLI aliases |
| `preset-box64-wine` | `box64-wine` + `dejavu_fonts` |
| `steam-arm64` | Experimental native ARM64 Steam & SteamCMD runtime bootstrapper (`oronix-steam-arm64`, `oronix-steamcmd-arm64`, `oronix-gpu-run`; downloads official Valve ARM64 binaries on first run) |
| `preset-steam-arm64` | `steam-arm64` + `dejavu_fonts` |
| `turnip-<slug>` | Prebuilt glibc KGSL Turnip Vulkan ICD for each variant in `drivers/drivers.json` (`standard`, `a8xx`, `banners-aio`, `8g2-oneui`, `710-720-test`) |
| `opengl-driver-turnip-<slug>` | Ready-to-mount `/run/opengl-driver` `buildEnv` (`hiPrio turnip-<slug>` + `lowPrio mesa`) |
| `panvk-<slug>` | Prebuilt glibc PanVK-kbase Vulkan ICD for Mali v6–v14 (`universal`, `/dev/mali0`, `libSPIRV-Tools-shared.so` patched) |
| `opengl-driver-panvk-<slug>` | Ready-to-mount `/run/opengl-driver` `buildEnv` (`hiPrio panvk-<slug>` + `lowPrio mesa`) |

## Native ARM64 Steam Usage / 原生 ARM64 Steam 使用说明

`steam-arm64` runs Valve's official native `linuxarm64` Steam client on Oronix without bundling proprietary Valve binaries into Nix.

`steam-arm64` 用于在 Oronix 上运行 Valve 官方原生 `linuxarm64` Steam 客户端（首次运行时直接从 Valve CDN 下载官方二进制，不在仓库内打包闭源资产）。

### Quick Start / 快速上手

```bash
# 1. Download & bootstrap Valve ARM64 Steam binaries / 首次拉取并初始化 Steam
oronix-steam-arm64 setup

# 2. Verify libraries, symbols, and lsof / 检查动态库、符号与 lsof
oronix-steam-arm64 doctor

# 3. Launch Steam UI / 启动 Steam 客户端
oronix-steam-arm64

# Stop cleanly when needed / 退出 Steam
oronix-steam-arm64 stop
```

### Steam UI (X11 CPU) vs. Games (Wayland GPU) / 客户端与游戏渲染分离说明

- **Why they are split / 为什么要分开**：
  - Steam's desktop UI (`steamwebhelper` / CEF) requires X11, and Oronix runs shm `xwayland-satellite -glamor none` without X11 GPU acceleration. `oronix-steam-arm64` therefore forces `SDL_VIDEODRIVER=x11`, `SDL_VIDEO_DRIVER=x11`, `GDK_BACKEND=x11`, and `GALLIUM_DRIVER=softpipe` (avoiding Mesa `llvmpipe` LLVM 21 SVE `SIGILL` on Armv9 phones without kernel SVE) so the Steam UI starts reliably.
  - Meanwhile, Oronix's hardware GPU path (**Turnip Vulkan + Mesa Zink over Wayland `zwp_linux_dmabuf_v1`**) works natively over Wayland.
  - Steam 桌面端（`steamwebhelper`）只走 X11，而 Oronix 的 `xwayland-satellite -glamor none` 无 X11 硬件加速，因此 `oronix-steam-arm64` 会强制客户端走 X11 + `softpipe`（同时规避未开内核 SVE 的 Armv9 手机上 `llvmpipe` JIT 触发 `SIGILL`）；但 Oronix 的 **Wayland + Turnip Vulkan + Mesa Zink 硬件显卡通路** 依然完整保留。

- **Important — NOT automatic for games yet / 注意：游戏目前不会自动切回显卡，需手动配置启动选项**：
  - Child processes launched by Steam inherit Steam's X11 + `softpipe` + Steam library paths unless restored.
  - Before applying X11 overrides, `oronix-steam-arm64` snapshots Oronix's original Wayland/GPU environment into `ORONIX_ORIG_*`. Use the bundled **`oronix-gpu-run`** helper in each game's **Steam Properties → Launch Options** (游戏右键 → 属性 → 启动选项) to restore Turnip + Zink + Wayland hardware acceleration:

  ```bash
  # Native Linux games (restores Wayland + Turnip/Zink + original NIX_LD_LIBRARY_PATH)
  # 原生 Linux 游戏（恢复 Wayland + Turnip/Zink 与原始 NIX_LD_LIBRARY_PATH）：
  oronix-gpu-run %command%

  # Force pure Wayland by also unsetting DISPLAY (recommended for Wine/Proton winewayland.drv or X11-preferring engines)
  # 强制纯 Wayland 并清除 DISPLAY（推荐用于 Wine/Proton 的 winewayland.drv 或优先选 X11 的引擎）：
  oronix-gpu-run --no-x11 %command%

  # Keep Steam's NIX_LD_LIBRARY_PATH if a native game depends on bundled Steam libraries
  # 若某原生游戏依赖 Steam 自带库，可保留 Steam 的 NIX_LD_LIBRARY_PATH：
  oronix-gpu-run --keep-steam-libs %command%

  # Inspect the restored GPU environment without launching a game / 查看还原后的显卡环境变量：
  oronix-gpu-run --print-env
  ```

  - For Windows games via custom Steam Play compatibility tools (`~/.local/share/Steam/compatibilitytools.d/`), wrap the compatibility tool entry script with `oronix-gpu-run --no-x11` (or restore `ORONIX_ORIG_*` + `unset DISPLAY`) so all Windows games automatically use `winewayland.drv` + Turnip/DXVK/VKD3D/Zink without per-game launch options.

### Prerequisites & Notes / 运行前提与说明

- Requires a **4 KiB page** ARM64 kernel with **ARMv8.1 LSE (`atomics`)** and an Oronix build whose `janux` runtime provides passive `set_robust_list`/`get_robust_list` fallback for Android Zygote seccomp.
- Steam hardcodes `/usr/bin/lsof` before `PATH`; `oronix-steam-arm64` automatically replaces Oronix's Stage-0 BusyBox `/usr/bin/lsof` symlink with real `lsof` on setup/launch (check with `oronix-steam-arm64 doctor`).

## USB Tools (`usb-tools`) & UsbBridge Companion / USB 工具集与伴生插件

`usb-tools` (`pname = "oronix-usb-tools"`) packages the three zero-dependency C11 Linux binaries vendored from [`Era-Nova/oronix-usbbridge/cli/`](https://github.com/Era-Nova/oronix-usbbridge):

- `oronix-usb` — `termux-usb`-compatible control CLI (`-l`, `-r`, `-e`, `--status`) over Oronix UsbServer (`jx_vusb_proto.h`).
- `oronix-usb-serial` — userspace USB-to-Serial bridge (`--rfc2217` / `--pty`) for CDC-ACM, CH340/CH341/CH9102/CH343, CP210x, FTDI, and PL2303 adapters.
- `oronix-usb-flash` — USB Mass Storage SCSI/BOT inspector, reader, and raw image flasher (`--info`, `--read`, `--write --yes-overwrite-device --verify`).

`catalog/updates-v1.json` ships the initial `"usbbridge"` `v1.0.0` entry for legacy fallback (`Oronix <= v0.5.9` / `v0.5.10-rc2`). Starting with `Oronix >= v0.5.10`, official stable APK releases from `Era-Nova/{oronix,oronix-keyboard,oronix-usbbridge}` self-publish single-hop `release-meta/release-manifest.json` directly from each repository without manual edits to `catalog/updates-v1.json`.

## Binary Cache / 二进制缓存

Lightweight Oronix derivations (`fonts-conf`, `doctor`, `gpu-tools`, `ai-tools`, `wm-niri`, `usb-tools`, `box64-wine`, `steam-arm64`, `turnip-*`, `panvk-*`, `opengl-driver-panvk-*`) are built on `aarch64-linux` CI (with `readelf -d` + `ldd -r` + `ctypes.CDLL(..., os.RTLD_NOW)` dynamic-linking verification for PanVK) and published to **`honkai.cachix.org`**:

```ini
extra-substituters = https://honkai.cachix.org
extra-trusted-public-keys = honkai.cachix.org-1:pl519y6s+PfkAR9Iqwsy5o5e+wjE2AZZrG9qB0SMrm8=
```

Upstream packages inside presets (`blender`, `krita`, `vscodium`, `llama-cpp-vulkan`, etc.) are served directly from `https://cache.nixos.org`.

## Updating Drivers, Syncing Upstream Tools & Verifying / 驱动更新、上游工具同步与本地验证

- **GPU driver catalog (`.github/workflows/update-drivers.yml`)**: refreshes `drivers/drivers.json` daily at `04:00 UTC` and commits only when upstream releases actually change (chaining `ci-cachix.yml` on change).
- **Upstream C-tool drift guard (`.github/workflows/sync-upstream-tools.yml`)**: compares vendored `pkgs/usb-tools/src/` (`Era-Nova/oronix-usbbridge/cli/`) and `pkgs/wm-niri/` (`Era-Nova/oronix/wm/oronix-wm-niri/`) against the latest stable upstream release daily at `05:00 UTC`; when changed, runs all unit/catalog/`nix flake check` gates and opens/updates a rolling PR on `chore/sync-upstream-tools` (never pushing directly to `master`).

```bash
# Refresh Turnip driver catalog (pure Python 3 stdlib)
python3 scripts/update_drivers.py

# Check whether drivers/drivers.json or vendored C tools are up to date (CI-friendly)
python3 scripts/update_drivers.py --check
python3 scripts/sync_upstream_tools.py --check

# Run unit tests & JSON <-> Flake cross-validation
PYTHONPATH=pkgs/doctor/src python3 -m unittest discover -s tests -v
python3 scripts/check_catalog_flake.py
python3 scripts/generate_store_index.py --check

# Verify Nix flake checks & outputs
nix flake show --all-systems
nix flake check
```

## License

[MIT](LICENSE) © 2026 qrzbing
