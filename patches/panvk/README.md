# PanVK Hotfix Patches

Local hotfix patches applied by [`.github/workflows/build-panvk-hotfix.yml`](../../.github/workflows/build-panvk-hotfix.yml) on top of upstream Mesa 27 + `zenithblue-oss/panvk-kbase-android`.

## Provenance & Base SHAs

| Component | Repository / Ref | Commit SHA |
|---|---|---|
| Mesa base | `https://gitlab.freedesktop.org/mesa/mesa.git` (`27.0.0-devel`) | `3d8cf514edb55209111fbda3dbc6d6cb48717af0` |
| Upstream PanVK repo | `zenithblue-oss/panvk-kbase-android` (`patches/mesa-27/0001..0039` + `docs/releases/v27.0.0-driver.md`) | `aaf77dcc926f10330066ac81295b629aa2f79e02` |
| Upstream Mesa-27 patch series tip | `zenithblue-oss/panvk-kbase-android` (`patches/mesa-27/0001..0039`, `driverInfo` `git-fd636af89c`) | `fd636af89c34e728d5b25c63636cfa635f1a5fe5` |
| Upstream PR #66 source | `zenithblue-oss/panvk-kbase-android#66` (`patches/jm-v7-wip/0176-kbase-close-imported-sync-files.patch`) | `85fdbf10302afc24866c743a1bff5a6f66b10e2d` |

## Patch List

### `0176-kbase-close-imported-sync-files-mesa27.patch`

- **Target:** `src/panfrost/vulkan/panvk_physical_device.c` (after applying `patches/mesa-27/0001..0039` onto Mesa `3d8cf514edb55209111fbda3dbc6d6cb48717af0`).
- **Why needed:**
  1. Upstream PR #66 (`kbase_cpu_sync` `sync_file` FD leak fix) is open against the Mesa 26.3 (`jm-v7-wip`) series and not yet merged or rebased onto `patches/mesa-27/`.
  2. Upstream `v27.0.0` dropped Linux glibc builds (`EMULATOR.zip`), which Oronix needs for Guest Linux aarch64 alongside the 16 KiB-aligned Android Bionic Host build.
- **Changes preserved from PR #66:**
  - `KBASE_CPU_SYNC_WAITING` UAF guard in `kbase_cpu_sync_signal()`.
  - Unlocked `poll()` displacement race detection loop + non-timeout waiter retirement in `kbase_cpu_sync_wait_one()`.
  - `kbase_sync_file_waiter_free()` retirement in `kbase_cpu_sync_signal()`, `kbase_cpu_sync_reset()`, `panvk_kbase_sync_set_pending()`, `kbase_cpu_sync_move()`, and `kbase_cpu_sync_finish()` (already present).
  - Replaces `dup(sync_file)` (`"dup() failed: %m"`) with `fcntl(sync_file, F_DUPFD_CLOEXEC, 0)` (`"sync_file duplication failed: %m"`).
- **Binary verification markers (`scripts/verify_panvk_artifact.py`):**
  - Requires `sync_file duplication failed: %m` and `PANVK_KBASE_DRI3` in `.rodata`.
  - Forbids `dup() failed: %m` in `.rodata`.
- **Retirement criteria:** Drop this hotfix patch once upstream merges PR #66 into `patches/mesa-27/` and publishes signed/verified `v27.x` builds covering both Host Android (16 KiB aligned) and Guest Linux glibc.
