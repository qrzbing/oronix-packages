# oronix-packages

Official external Nix Flake and static metadata catalog for **[Oronix](https://github.com/qrzbing/oronix)** (rootless Linux GUI runtime on Android).

Oronix 官方外部 Nix Flake 与静态元数据目录仓库，提供零编译移动端软件包、预构建 Turnip KGSL Vulkan 驱动与官方实例预设。

---

## Architecture / 仓库结构

- **Zero C compilation on mobile / 移动端零 C 编译**: Heavy upstream packages come straight from `cache.nixos.org`; Turnip derivations wrap prebuilt glibc `-Linux.zip` releases with `stdenvNoCC + autoPatchelfHook + unzip`.
- **Single source of truth / 单一事实来源**:
  - `drivers/drivers.json` — Daily-updated static Turnip catalog (`The412Banner/Banners-Turnip` host + guest assets, SHA-256 digests, variant fallback orders, and Adreno/SoC recommendation rules). `pkgs/turnip/default.nix` reads this file directly.
  - `templates/index.json` — Static catalog of official Oronix instance presets with bilingual (`en` / `zh-CN`) metadata, portable instance settings, and thin CLI launchers.
  - `pkgs/` — Modular Nix derivations exported via `packages`, `overlays.default`, and `checks`.

## Exported Packages / 导出包列表

### Cross-platform (`aarch64-linux`, `x86_64-linux`)

| Attribute | Description / 说明 |
| --- | --- |
| `fonts-conf` | Oronix fontconfig XML (Android font filtering, Office metric fallbacks, Latin + CJK SC priority) |
| `gpu-tools` | `oronix-gpu-info` Vulkan & Wayland EGL inspection script |
| `ai-tools` | `oronix-ai-devices` & `oronix-llama-webui` local Vulkan AI helper scripts |
| `preset-kde` | Dolphin, `kde-cli-tools`, `shared-mime-info`, `kio-extras`, `breeze-icons` |
| `preset-gpu-benchmark` | `vkmark`, `glmark2`, `mesa-demos`, `vulkan-tools`, `gpu-tools` |
| `preset-creative` | `blender`, `krita`, `breeze-icons` |
| `preset-dev` | `vscodium`, `zed-editor`, `git`, `ripgrep`, `fd`, `foot` |
| `preset-vulkan-ai` | `llama-cpp-vulkan`, `vulkan-tools`, `curl`, `ai-tools` |
| `preset-office-fonts` | `carlito`, `caladea`, `liberation_ttf`, `dejavu_fonts` |

### ARM64 only (`aarch64-linux`)

| Attribute | Description / 说明 |
| --- | --- |
| `box64-wine` | RPATH-patched Box64 + x86_64 Wine WoW64 (`winewayland.drv`) + DXVK (64/32-bit) + `oronix-box64`, `oronix-wine`, `oronix-dxvk-setup`, `oronix-wine-run`, `oronix-wine-dxvk`, and CLI aliases |
| `preset-box64-wine` | `box64-wine` + `dejavu_fonts` |
| `turnip-<slug>` | Prebuilt glibc KGSL Turnip Vulkan ICD for each variant in `drivers/drivers.json` (`standard`, `a8xx`, `banners-aio`, `8g2-oneui`, `710-720-test`) |
| `opengl-driver-turnip-<slug>` | Ready-to-mount `/run/opengl-driver` `buildEnv` (`hiPrio turnip-<slug>` + `lowPrio mesa`) |

## Binary Cache / 二进制缓存

Lightweight Oronix derivations (`fonts-conf`, `gpu-tools`, `ai-tools`, `box64-wine`, `turnip-*`) are built on `aarch64-linux` CI and published to **`honkai.cachix.org`**:

```ini
extra-substituters = https://honkai.cachix.org
extra-trusted-public-keys = honkai.cachix.org-1:pl519y6s+PfkAR9Iqwsy5o5e+wjE2AZZrG9qB0SMrm8=
```

Upstream packages inside presets (`blender`, `krita`, `vscodium`, `llama-cpp-vulkan`, etc.) are served directly from `https://cache.nixos.org`.

## Updating Drivers & Verifying / 驱动更新与本地验证

GitHub Actions (`.github/workflows/update-drivers.yml`) refreshes `drivers/drivers.json` daily at `04:00 UTC` and commits only when upstream releases actually change.

```bash
# Refresh Turnip driver catalog (pure Python 3 stdlib)
python3 scripts/update_drivers.py

# Check whether drivers/drivers.json is up to date (CI-friendly)
python3 scripts/update_drivers.py --check

# Run unit tests & JSON <-> Flake cross-validation
python3 -m unittest discover -s tests -v
python3 scripts/check_catalog_flake.py

# Verify Nix flake checks & outputs
nix flake show --all-systems
nix flake check
```

## License

[MIT](LICENSE) © 2026 qrzbing
