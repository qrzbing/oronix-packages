"""GPU device node, ICD/Zink shim, and Vulkan/EGL probes (#6-#8)."""

from __future__ import annotations

import ctypes
import errno
import glob
import json
import os
import platform
import re
import resource
import shutil
import stat
import struct
import subprocess
import time
from typing import Any

from ..schema import (
    STATUS_FAIL,
    STATUS_INFO,
    STATUS_PASS,
    STATUS_WARN,
    ProbeResult,
)

GPU_DEVICE_RELPATHS: tuple[str, ...] = (
    "kgsl-3d0",
    "mali0",
    "dma_heap/system",
    "dma_heap/system-uncached",
    "ion",
)

_VK_DEVICE_TYPE_NAMES: dict[int, str] = {
    0: "OTHER",
    1: "INTEGRATED_GPU",
    2: "DISCRETE_GPU",
    3: "VIRTUAL_GPU",
    4: "CPU",
}

_KERNEL_VER_RE = re.compile(r"^(\d+)\.(\d+)")
_PANVK_STORE_TAG_RE = re.compile(r"-panvk-oronix-[a-z0-9]+-([A-Za-z0-9._+-]+)(?:/|$)")
_PANVK_UPSTREAM_INFO_RE = re.compile(
    rb"\x00(Mesa (\d+\.\d+\.\d+[-.0-9A-Za-z]*) \(git-([0-9a-f]{7,40})(?:, [^)\x00]*)?\))\x00"
)
_PANVK_LEGACY_INFO_RE = re.compile(
    rb"(PanVK-kbase ([^\x00]{1,64}) \(Mesa (\d+\.\d+\.\d+[-.0-9A-Za-z]*) \(git-([0-9a-f]{7,40})\)\))\x00"
)
_PANVK_PATCH_LEVEL_RE = re.compile(r"\bp0*(\d+)\b")
_PANVK_HOTFIX_TAG_RE = re.compile(r"(?i)(?:-oronix[.-]|(?:\+|-)pr66\b)")

# Known unpatched zenithblue-oss/panvk-kbase-android commits/tags affected by the
# kbase_cpu_sync_wait_one() sync_file FD leak (upstream PR #66 unmerged).
_PANVK_KNOWN_AFFECTED_GIT_PREFIXES: tuple[str, ...] = (
    "795ca7ff",  # panvk-kbase-v26.3.1 (Mesa 26.3.0-devel p0175)
    "fd636af8",  # upstream v27.0.0 (Mesa 27.0.0-devel without PR #66)
    "5a07217f",  # panvk-kbase-v0.1.0-rc4 / beta.*
    "54376028",  # panvk-kbase-v0.1.0-rc4-lowmem
)
_PANVK_KNOWN_AFFECTED_EXACT_TAGS: frozenset[str] = frozenset(
    {
        "panvk-kbase-v26.3.1",
        "panvk-kbase-v27.0.0",
    }
)
_PANVK_MAX_SCAN_FILE_BYTES = 128 * 1024 * 1024
_PANVK_MAX_RODATA_BYTES = 64 * 1024 * 1024
_PANVK_SCAN_CHUNK_BYTES = 256 * 1024
_PANVK_SCAN_OVERLAP_BYTES = 256

_PANVK_SYNC_LEAK_REM_EN = (
    "Known PanVK-kbase sync_file FD leak on Linux >= 6.0 (upstream PR #66 unmerged): "
    "exhausts RLIMIT_NOFILE (~2 FDs/frame) causing ErrorOutOfHostMemory/hangs. "
    "Set Host GPU mode to System Vulkan, monitor /proc/<pid>/fd, and upgrade Guest PanVK once patched."
)
_PANVK_SYNC_LEAK_REM_ZH = (
    "当前 PanVK-kbase 在 Linux >= 6.0 存在已知 sync_file FD 泄漏（上游 PR #66 未合并），"
    "每帧泄漏约 2 个 FD，耗尽 RLIMIT_NOFILE 后会报 ErrorOutOfHostMemory 并卡死。"
    "建议宿主机 GPU 切为「系统 Vulkan」、留意 /proc/<pid>/fd，并在含修复版本发布后升级 Guest PanVK。"
)


def _parse_kernel_major_minor(release: str) -> tuple[int, int] | None:
    m = _KERNEL_VER_RE.match((release or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def _get_nofile_limits() -> tuple[int | None, int | None]:
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return (None if soft < 0 else int(soft), None if hard < 0 else int(hard))
    except (OSError, ValueError, AttributeError):
        return (None, None)


def _extract_panvk_store_tag(*paths: str) -> str:
    for raw in paths:
        if not raw:
            continue
        m = _PANVK_STORE_TAG_RE.search(raw)
        if m:
            return m.group(1)
    return ""


def _find_elf64_rodata_span(fh: Any, file_size: int) -> tuple[int, int] | None:
    """Return (offset, size) of .rodata in a 64-bit ELF, or None if unavailable."""
    fh.seek(0)
    ehdr = fh.read(64)
    if len(ehdr) < 64 or ehdr[:4] != b"\x7fELF" or ehdr[4] != 2:
        return None
    endian = "<" if ehdr[5] == 1 else (">" if ehdr[5] == 2 else "")
    if not endian:
        return None
    (e_shoff,) = struct.unpack_from(endian + "Q", ehdr, 40)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(endian + "HHH", ehdr, 58)
    if (
        e_shoff <= 0
        or e_shentsize < 64
        or e_shnum <= 0
        or e_shnum > 4096
        or e_shstrndx >= e_shnum
        or e_shoff + e_shnum * e_shentsize > file_size
    ):
        return None

    shstr_hdr_off = e_shoff + e_shstrndx * e_shentsize
    fh.seek(shstr_hdr_off)
    shstr_hdr = fh.read(64)
    if len(shstr_hdr) < 64:
        return None
    shstr_off, shstr_sz = struct.unpack_from(endian + "QQ", shstr_hdr, 24)
    if shstr_sz <= 0 or shstr_sz > 1024 * 1024 or shstr_off + shstr_sz > file_size:
        return None

    fh.seek(shstr_off)
    shstrtab = fh.read(shstr_sz)
    for idx in range(e_shnum):
        fh.seek(e_shoff + idx * e_shentsize)
        shdr = fh.read(64)
        if len(shdr) < 64:
            break
        sh_name, _sh_type, _sh_flags, _sh_addr, sh_offset, sh_size = struct.unpack_from(
            endian + "IIQQQQ", shdr, 0
        )
        if sh_name >= len(shstrtab):
            continue
        end = shstrtab.find(b"\x00", sh_name)
        sec_name = shstrtab[sh_name : end if end >= 0 else len(shstrtab)]
        if sec_name == b".rodata" and sh_size > 0 and sh_offset + sh_size <= file_size:
            return (int(sh_offset), int(min(sh_size, _PANVK_MAX_RODATA_BYTES)))
    return None


def _inspect_panvk_binary(so_path: str) -> dict[str, Any]:
    """Safely stream-scan .rodata of a PanVK ICD binary for kbase identity and PR #66 markers."""
    info: dict[str, Any] = {
        "scanned": False,
        "is_kbase": False,
        "driver_info": "",
        "mesa_version": "",
        "git_sha": "",
        "has_sync_file_import": False,
        "has_pr66_marker": False,
        "has_unpatched_dup_str": False,
    }
    if not so_path:
        return info
    try:
        st = os.stat(so_path)
    except OSError:
        return info
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _PANVK_MAX_SCAN_FILE_BYTES:
        return info

    try:
        with open(so_path, "rb") as fh:
            span = _find_elf64_rodata_span(fh, st.st_size)
            if span is not None:
                start_off, scan_len = span
            else:
                start_off, scan_len = 0, min(st.st_size, _PANVK_MAX_RODATA_BYTES)

            fh.seek(start_off)
            remaining = scan_len
            prev_tail = b""
            while remaining > 0:
                chunk = fh.read(min(_PANVK_SCAN_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                buf = prev_tail + chunk

                if not info["is_kbase"] and (
                    b"PANVK_KBASE_DRI3" in buf
                    or b"Invalid sync_file fd: %d" in buf
                    or b"kbase_kmod" in buf
                ):
                    info["is_kbase"] = True
                if not info["has_sync_file_import"] and b"Invalid sync_file fd: %d" in buf:
                    info["has_sync_file_import"] = True
                if not info["has_pr66_marker"] and b"sync_file duplication failed: %m" in buf:
                    info["has_pr66_marker"] = True
                if not info["has_unpatched_dup_str"] and b"dup() failed: %m" in buf:
                    info["has_unpatched_dup_str"] = True

                if not info["driver_info"]:
                    m_up = _PANVK_UPSTREAM_INFO_RE.search(buf)
                    if m_up:
                        info["driver_info"] = m_up.group(1).decode("utf-8", errors="replace")
                        info["mesa_version"] = m_up.group(2).decode("utf-8", errors="replace")
                        info["git_sha"] = m_up.group(3).decode("utf-8", errors="replace")
                    else:
                        m_leg = _PANVK_LEGACY_INFO_RE.search(buf)
                        if m_leg:
                            info["driver_info"] = m_leg.group(1).decode("utf-8", errors="replace")
                            info["mesa_version"] = m_leg.group(3).decode("utf-8", errors="replace")
                            info["git_sha"] = m_leg.group(4).decode("utf-8", errors="replace")

                prev_tail = buf[-_PANVK_SCAN_OVERLAP_BYTES:]
            info["scanned"] = True
    except OSError:
        return info
    return info


def _classify_panvk_sync_file_status(bin_info: dict[str, Any], store_tag: str) -> str:
    """Classify sync_file FD leak status with strict false-positive avoidance.

    Returns one of: 'patched', 'affected_unpatched', 'not_kbase', 'unknown'.
    """
    if bin_info.get("has_pr66_marker"):
        return "patched"

    tag_low = (store_tag or "").strip().lower()
    if tag_low and _PANVK_HOTFIX_TAG_RE.search(tag_low) and not bin_info.get("has_unpatched_dup_str"):
        return "patched"

    if bin_info.get("scanned") and not bin_info.get("is_kbase") and not tag_low:
        return "not_kbase"

    git_sha = str(bin_info.get("git_sha") or "").lower()
    drv_info = str(bin_info.get("driver_info") or "")
    has_sync_import = bool(bin_info.get("has_sync_file_import"))

    known_affected_by_binary = False
    if has_sync_import or bin_info.get("is_kbase"):
        if any(git_sha.startswith(pfx) for pfx in _PANVK_KNOWN_AFFECTED_GIT_PREFIXES):
            known_affected_by_binary = True
        elif drv_info.startswith("PanVK-kbase "):
            known_affected_by_binary = True
        elif drv_info.startswith("Mesa 26.3.") and bin_info.get("has_unpatched_dup_str"):
            m_pl = _PANVK_PATCH_LEVEL_RE.search(drv_info)
            if m_pl and int(m_pl.group(1)) <= 175:
                known_affected_by_binary = True

    known_affected_by_tag = bool(
        tag_low
        and not _PANVK_HOTFIX_TAG_RE.search(tag_low)
        and (
            tag_low in _PANVK_KNOWN_AFFECTED_EXACT_TAGS
            or tag_low.startswith("panvk-kbase-v0.1.0-")
            or tag_low.startswith("g615-v11-csf-")
        )
    )

    if known_affected_by_binary or known_affected_by_tag:
        return "affected_unpatched"

    return "unknown"


def _errno_name(err: int) -> str:
    return errno.errorcode.get(err, f"ERRNO_{err}")


def probe_device_nodes(*, dev_root: str = "/dev") -> ProbeResult:
    """#6 Inspect 5 GPU/DMA device nodes with lstat + O_RDONLY|O_NONBLOCK|O_CLOEXEC (NEVER ioctl)."""
    t0 = time.monotonic()
    nodes: dict[str, dict[str, Any]] = {}
    readable_gpu: list[str] = []
    denied_gpu: list[str] = []
    readable_alloc: list[str] = []
    denied_alloc: list[str] = []

    for rel in GPU_DEVICE_RELPATHS:
        full = os.path.join(dev_root, rel)
        key = f"/dev/{rel}"
        entry: dict[str, Any] = {
            "exists": False,
            "is_char": False,
            "readable": False,
            "errno": "",
        }
        try:
            st = os.lstat(full)
            entry["exists"] = True
            entry["is_char"] = stat.S_ISCHR(st.st_mode)
        except OSError as exc:
            entry["errno"] = _errno_name(exc.errno or 0)
            nodes[key] = entry
            continue

        fd = -1
        try:
            fd = os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            entry["readable"] = True
            entry["errno"] = "OK"
            if rel in ("kgsl-3d0", "mali0"):
                readable_gpu.append(key)
            else:
                readable_alloc.append(key)
        except OSError as exc:
            entry["errno"] = _errno_name(exc.errno or 0)
            if rel in ("kgsl-3d0", "mali0"):
                denied_gpu.append(f"{key}({entry['errno']})")
            else:
                denied_alloc.append(f"{key}({entry['errno']})")
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        nodes[key] = entry

    ms = int((time.monotonic() - t0) * 1000)
    metrics: dict[str, Any] = {
        "nodes": nodes,
        "readable_gpu": readable_gpu,
        "readable_alloc": readable_alloc,
        "mali_kbase_ready": ("/dev/mali0" in readable_gpu and bool(readable_alloc)),
        "dma_heap_uncached": bool(nodes.get("/dev/dma_heap/system-uncached", {}).get("readable")),
    }
    detail = ", ".join(
        f"{k}={'OK' if v['readable'] else (v['errno'] or 'MISSING')}"
        for k, v in nodes.items()
    )

    if readable_gpu:
        if denied_alloc and not readable_alloc and "/dev/mali0" in readable_gpu:
            return ProbeResult(
                id="gpu.device_nodes",
                subsystem="gpu",
                status=STATUS_WARN,
                duration_ms=ms,
                summary=f"GPU node readable ({', '.join(readable_gpu)}), but dma_heap/ion denied",
                detail=detail,
                remediation_id="gpu_dma_heap_denied",
                remediation_en="GPU node is accessible but DMA-BUF heap open was denied; zero-copy dmabuf may fall back to wl_shm.",
                remediation_zh="GPU 节点可读，但 dma_heap/ion 节点被拒，零拷贝 dmabuf 可能退回 wl_shm 路径。",
                metrics=metrics,
            )
        return ProbeResult(
            id="gpu.device_nodes",
            subsystem="gpu",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"Hardware GPU nodes accessible: {', '.join(readable_gpu + readable_alloc)}",
            detail=detail,
            remediation_id="ok",
            metrics=metrics,
        )

    if denied_gpu:
        return ProbeResult(
            id="gpu.device_nodes",
            subsystem="gpu",
            status=STATUS_WARN,
            duration_ms=ms,
            summary=f"GPU device exists but open denied: {', '.join(denied_gpu)}",
            detail=detail,
            remediation_id="gpu_node_eacces",
            remediation_en="Android SELinux denied direct GPU node access; switch Host GPU mode to System Vulkan or use software rendering.",
            remediation_zh="Android SELinux 拒绝直接打开 GPU 设备节点；可在设置中尝试系统 Vulkan 合成器或使用软件渲染。",
            metrics=metrics,
        )

    return ProbeResult(
        id="gpu.device_nodes",
        subsystem="gpu",
        status=STATUS_INFO,
        duration_ms=ms,
        summary="No Android hardware GPU nodes (/dev/kgsl-3d0, /dev/mali0); software/host rendering mode",
        detail=detail,
        remediation_id="gpu_software_only",
        remediation_en="No Android GPU character devices found in guest; software rendering (llvmpipe) is expected on this host.",
        remediation_zh="容器内未发现安卓硬件 GPU 节点，当前环境将使用软件渲染或宿主默认图形链路。",
        metrics=metrics,
    )


def _inspect_icd_json(path: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "path": path,
        "real_path": os.path.realpath(path),
        "exists": os.path.isfile(path),
        "library_path": "",
        "resolved_library_path": "",
        "library_exists": False,
        "family": "other",
        "error": "",
    }
    if not info["exists"]:
        info["error"] = "missing"
        return info
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            doc = json.load(fh)
        lib = str((doc.get("ICD") or {}).get("library_path", ""))
        info["library_path"] = lib
        if lib:
            resolved_lib = lib if os.path.isabs(lib) else os.path.join(os.path.dirname(info["real_path"]), lib)
            info["library_exists"] = os.path.exists(resolved_lib) or ("/" not in lib)
            if os.path.isfile(resolved_lib):
                info["resolved_library_path"] = os.path.realpath(resolved_lib)
        # Per M1 F6: match package/library token on resolved target rather than buildEnv wrapper name.
        token = f"{os.path.basename(info['real_path'])} {lib} {info['real_path']}".lower()
        if "panvk" in token or "panfrost" in token:
            info["family"] = "panvk"
        elif "freedreno" in token or "turnip" in token:
            info["family"] = "turnip"
        elif "lvp" in token or "lavapipe" in token:
            info["family"] = "lavapipe"
    except (OSError, ValueError, TypeError) as exc:
        info["error"] = str(exc)
    return info


def probe_icd_zink_shim(
    *,
    runtime_dir: str | None = None,
    icd_dir: str = "/run/opengl-driver/share/vulkan/icd.d",
    kernel_release: str | None = None,
    nofile_limit: tuple[int | None, int | None] | None = None,
) -> ProbeResult:
    """#7 Verify VK_DRIVER_FILES, ICD JSONs, PanVK kbase/DRI3/sync_file health, and libzinkkopper.so (isolated)."""
    t0 = time.monotonic()
    rt_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0"
    vk_env = os.environ.get("VK_DRIVER_FILES") or os.environ.get("VK_ICD_FILENAMES") or ""
    panvk_dri3 = os.environ.get("PANVK_KBASE_DRI3", "")
    broken_pan_env = os.environ.get("PAN_I_WANT_A_BROKEN_VULKAN_DRIVER", "")
    wl_dmabuf_exists = os.path.exists(os.path.join(rt_dir, "wl-dmabuf"))
    shim_path = os.path.join(rt_dir, "libzinkkopper.so")
    zink_env = (
        os.environ.get("MESA_LOADER_DRIVER_OVERRIDE") == "zink"
        or os.environ.get("GALLIUM_DRIVER") == "zink"
    )
    k_release = kernel_release if kernel_release is not None else platform.release()
    k_ver = _parse_kernel_major_minor(k_release)
    kernel_ge_6 = bool(k_ver is not None and k_ver >= (6, 0))
    nofile_soft, nofile_hard = nofile_limit if nofile_limit is not None else _get_nofile_limits()

    env_icds = [_inspect_icd_json(p) for p in vk_env.split(":") if p.strip()]
    dir_icds = [_inspect_icd_json(p) for p in sorted(glob.glob(os.path.join(icd_dir, "*.json")))]

    active_icds = env_icds if env_icds else dir_icds
    active_families = sorted({item["family"] for item in active_icds if item["exists"]})

    # Tighten PanVK detection so stock Mesa's bundled panfrost_icd.*.json does not false-trigger.
    marker_icd = ""
    marker_path = os.path.join(icd_dir, ".oronix-gpu-driver")
    if os.path.isfile(marker_path):
        try:
            with open(marker_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read(256).splitlines():
                    stripped = line.strip()
                    if stripped:
                        marker_icd = stripped
                        break
        except OSError:
            marker_icd = ""

    def _is_oronix_panvk_icd(item: dict[str, Any]) -> bool:
        if not item["exists"]:
            return False
        rp = str(item.get("real_path", "")).lower()
        lp = str(item.get("library_path", "")).lower()
        rlp = str(item.get("resolved_library_path", "")).lower()
        return "-panvk-oronix-" in rp or "-panvk-oronix-" in lp or "-panvk-oronix-" in rlp

    active_panvk_icd: dict[str, Any] | None = None
    if env_icds:
        for item in env_icds:
            if (item["exists"] and item["family"] == "panvk") or _is_oronix_panvk_icd(item):
                active_panvk_icd = item
                break
        is_panvk = active_panvk_icd is not None
    else:
        if marker_icd.lower().startswith("panfrost_icd."):
            for item in dir_icds:
                if item["exists"] and os.path.basename(item["path"]) == marker_icd:
                    active_panvk_icd = item
                    break
        if active_panvk_icd is None:
            for item in dir_icds:
                if _is_oronix_panvk_icd(item):
                    active_panvk_icd = item
                    break
        is_panvk = marker_icd.lower().startswith("panfrost_icd.") or active_panvk_icd is not None

    panvk_bin: dict[str, Any] = {}
    panvk_store_tag = ""
    panvk_sync_status = ""
    if is_panvk and active_panvk_icd is not None:
        panvk_store_tag = _extract_panvk_store_tag(
            str(active_panvk_icd.get("real_path", "")),
            str(active_panvk_icd.get("resolved_library_path", "")),
            str(active_panvk_icd.get("library_path", "")),
        )
        panvk_so = str(active_panvk_icd.get("resolved_library_path") or "")
        panvk_bin = _inspect_panvk_binary(panvk_so)
        panvk_sync_status = _classify_panvk_sync_file_status(panvk_bin, panvk_store_tag)

    metrics: dict[str, Any] = {
        "vk_driver_files": vk_env,
        "env_icd_count": len(env_icds),
        "dir_icd_count": len(dir_icds),
        "families": active_families,
        "wl_dmabuf": wl_dmabuf_exists,
        "panvk_kbase_dri3": panvk_dri3,
        "kernel_release": k_release,
        "kernel_dma_buf_sync_file": kernel_ge_6,
        "rlimit_nofile_soft": nofile_soft,
        "rlimit_nofile_hard": nofile_hard,
        "zink_enabled": zink_env,
        "shim_exists": os.path.exists(shim_path),
        "shim_loaded": False,
    }
    if is_panvk:
        metrics.update(
            {
                "panvk_kbase": bool(panvk_bin.get("is_kbase") or panvk_store_tag),
                "panvk_driver_info": str(panvk_bin.get("driver_info") or ""),
                "panvk_store_tag": panvk_store_tag,
                "panvk_sync_file_status": panvk_sync_status,
            }
        )

    errors: list[str] = []
    dri3_warnings: list[str] = []
    other_warnings: list[str] = []

    for item in env_icds:
        if not item["exists"]:
            errors.append(f"VK_DRIVER_FILES missing: {item['path']}")
        elif item["error"]:
            errors.append(f"ICD JSON invalid ({item['path']}): {item['error']}")
        elif item["library_path"] and not item["library_exists"]:
            errors.append(f"ICD library missing: {item['library_path']}")

    if is_panvk:
        if wl_dmabuf_exists and panvk_dri3 != "1":
            dri3_warnings.append("wl-dmabuf is active for PanVK, but PANVK_KBASE_DRI3!=1")
        elif not wl_dmabuf_exists and panvk_dri3 == "1":
            dri3_warnings.append("PANVK_KBASE_DRI3=1 is set while wl-dmabuf marker is absent")
    if broken_pan_env:
        other_warnings.append("PAN_I_WANT_A_BROKEN_VULKAN_DRIVER is set (disrecommended)")

    panvk_sync_leak_active = bool(
        is_panvk
        and panvk_sync_status == "affected_unpatched"
        and kernel_ge_6
        and (panvk_dri3 == "1" or wl_dmabuf_exists)
    )

    # Load libzinkkopper.so with RTLD_NOW inside this isolated child to catch RELR / symbol regressions.
    shim_error = ""
    if metrics["shim_exists"]:
        try:
            ctypes.CDLL(shim_path, mode=os.RTLD_NOW)
            metrics["shim_loaded"] = True
        except OSError as exc:
            shim_error = str(exc)
            errors.append(f"dlopen({shim_path}, RTLD_NOW) failed: {shim_error}")

    ms = int((time.monotonic() - t0) * 1000)
    detail_parts = [
        f"families={active_families or ['none']}",
        f"dir_icds={len(dir_icds)}",
        f"wl_dmabuf={wl_dmabuf_exists}",
        f"PANVK_KBASE_DRI3={panvk_dri3 or 'unset'}",
        f"shim={'loaded' if metrics['shim_loaded'] else ('failed' if shim_error else 'absent')}",
    ]
    if is_panvk:
        drv_label = panvk_bin.get("driver_info") or panvk_store_tag or "unknown"
        nofile_lbl = f"{nofile_soft}/{nofile_hard}" if nofile_soft is not None else "unknown"
        detail_parts.append(
            f"panvk={drv_label}, sync_fix={panvk_sync_status or 'unknown'}, "
            f"kernel={k_release or 'unknown'}, nofile={nofile_lbl}"
        )
    detail = ", ".join(detail_parts)

    if shim_error:
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="libzinkkopper.so failed RTLD_NOW load",
            detail=f"{shim_error}; {detail}",
            remediation_id="zinkkopper_load_failed",
            remediation_en="libzinkkopper.so could not be loaded (symbol/ABI mismatch); update Oronix APK or disable Zink.",
            remediation_zh="libzinkkopper.so 加载失败（符号或 ABI 不匹配），请升级 Oronix APK 或在设置中暂时关闭 Zink。",
            metrics=metrics,
        )

    if errors:
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="; ".join(errors[:2]),
            detail=detail,
            remediation_id="vk_icd_missing",
            remediation_en="Configured Vulkan ICD file or shared library is missing; reinstall GPU driver in Oronix GPU Driver settings.",
            remediation_zh="VK_DRIVER_FILES 指向的 Vulkan ICD JSON 或驱动 .so 不存在，请在 Oronix「GPU 驱动」页重新配置或重置默认 Mesa。",
            metrics=metrics,
        )

    if dri3_warnings:
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="; ".join(dri3_warnings + other_warnings),
            detail=detail,
            remediation_id="panvk_dri3_mismatch",
            remediation_en="PANVK_KBASE_DRI3 does not match /run/user/0/wl-dmabuf state; reopen shell or restart the instance.",
            remediation_zh="PanVK 的 PANVK_KBASE_DRI3 与 /run/user/0/wl-dmabuf 标记状态不一致，请重开终端或重启实例以重新同步环境。",
            metrics=metrics,
        )

    if panvk_sync_leak_active:
        ver_label = panvk_store_tag or panvk_bin.get("driver_info") or "panvk-kbase"
        k_short = f"{k_ver[0]}.{k_ver[1]}" if k_ver else (k_release or ">=6.0")
        nofile_note = f", NOFILE={nofile_soft}" if nofile_soft is not None else ""
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_WARN,
            duration_ms=ms,
            summary=(
                f"Unpatched PanVK ({ver_label}) leaks sync_file FDs on kernel {k_short} "
                f"with DRI3/dmabuf{nofile_note}"
            ),
            detail=detail,
            remediation_id="panvk_sync_file_fd_leak",
            remediation_en=_PANVK_SYNC_LEAK_REM_EN,
            remediation_zh=_PANVK_SYNC_LEAK_REM_ZH,
            metrics=metrics,
        )

    if other_warnings:
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="; ".join(other_warnings),
            detail=detail,
            remediation_id="panvk_dri3_mismatch",
            remediation_en="Remove PAN_I_WANT_A_BROKEN_VULKAN_DRIVER from environment variables and restart the instance.",
            remediation_zh="请移除环境变量 PAN_I_WANT_A_BROKEN_VULKAN_DRIVER 并重启实例。",
            metrics=metrics,
        )

    if not active_icds and not metrics["shim_exists"]:
        return ProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status=STATUS_INFO,
            duration_ms=ms,
            summary="No custom VK_DRIVER_FILES or /run/opengl-driver ICDs configured",
            detail=detail,
            remediation_id="vk_icd_default",
            metrics=metrics,
        )

    return ProbeResult(
        id="gpu.icd_zink_shim",
        subsystem="gpu",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"ICD & shim ok (families={','.join(active_families) or 'default'}, shim={'ok' if metrics['shim_loaded'] else 'absent'})",
        detail=detail,
        remediation_id="ok",
        metrics=metrics,
    )


class _VkApplicationInfo(ctypes.Structure):
    _fields_ = [
        ("sType", ctypes.c_uint32),
        ("pNext", ctypes.c_void_p),
        ("pApplicationName", ctypes.c_char_p),
        ("applicationVersion", ctypes.c_uint32),
        ("pEngineName", ctypes.c_char_p),
        ("engineVersion", ctypes.c_uint32),
        ("apiVersion", ctypes.c_uint32),
    ]


class _VkInstanceCreateInfo(ctypes.Structure):
    _fields_ = [
        ("sType", ctypes.c_uint32),
        ("pNext", ctypes.c_void_p),
        ("flags", ctypes.c_uint32),
        ("pApplicationInfo", ctypes.c_void_p),
        ("enabledLayerCount", ctypes.c_uint32),
        ("ppEnabledLayerNames", ctypes.c_void_p),
        ("enabledExtensionCount", ctypes.c_uint32),
        ("ppEnabledExtensionNames", ctypes.c_void_p),
    ]


def _probe_vulkan_via_cli(timeout_sec: float = 2.5) -> dict[str, Any] | None:
    exe = shutil.which("vulkaninfo")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "--summary"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"source": "vulkaninfo", "error": str(exc), "devices": []}

    if proc.returncode != 0:
        return {"source": "vulkaninfo", "error": (proc.stderr or proc.stdout).strip()[:200], "devices": []}

    devices: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line.startswith("GPU") and line.endswith(":"):
            if cur:
                devices.append(cur)
                cur = {}
            continue
        if "=" not in line:
            continue
        key, val = [part.strip() for part in line.split("=", 1)]
        if key in ("deviceName", "apiVersion", "deviceType", "driverName", "driverInfo", "driverVersion"):
            cur[key] = val
    if cur:
        devices.append(cur)
    return {"source": "vulkaninfo", "error": "", "devices": devices}


def _load_shared_lib(env_var: str, fallback: str) -> tuple[ctypes.CDLL | None, str]:
    candidates: list[str] = []
    env_path = os.environ.get(env_var, "").strip()
    if env_path and os.path.isabs(env_path) and os.path.exists(env_path):
        candidates.append(env_path)
    candidates.append(fallback)
    last_err = ""
    for cand in candidates:
        try:
            return ctypes.CDLL(cand), ""
        except OSError as exc:
            last_err = str(exc)
    return None, f"{fallback} unavailable: {last_err}"


def _probe_vulkan_via_ctypes() -> dict[str, Any]:
    out: dict[str, Any] = {"source": "ctypes", "error": "", "devices": [], "loader_missing": False}
    vk, err = _load_shared_lib("ORONIX_DOCTOR_LIBVULKAN", "libvulkan.so.1")
    if vk is None:
        out["error"] = err
        out["loader_missing"] = True
        return out

    try:
        create_inst = vk.vkCreateInstance
        create_inst.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        create_inst.restype = ctypes.c_int32

        destroy_inst = vk.vkDestroyInstance
        destroy_inst.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        destroy_inst.restype = None

        enum_devs = vk.vkEnumeratePhysicalDevices
        enum_devs.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        enum_devs.restype = ctypes.c_int32

        get_props = vk.vkGetPhysicalDeviceProperties
        get_props.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        get_props.restype = None

        get_props2 = getattr(vk, "vkGetPhysicalDeviceProperties2", None)
        if get_props2 is not None:
            get_props2.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            get_props2.restype = None
    except AttributeError as exc:
        out["error"] = f"missing Vulkan symbol: {exc}"
        return out

    app = _VkApplicationInfo(
        sType=0,
        pNext=None,
        pApplicationName=b"oronix-doctor",
        applicationVersion=1,
        pEngineName=b"oronix-doctor",
        engineVersion=1,
        apiVersion=(1 << 22) | (1 << 12),
    )
    ci = _VkInstanceCreateInfo(
        sType=1,  # VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO
        pNext=None,
        flags=0,
        pApplicationInfo=ctypes.addressof(app),
        enabledLayerCount=0,
        ppEnabledLayerNames=None,
        enabledExtensionCount=0,
        ppEnabledExtensionNames=None,
    )
    instance = ctypes.c_void_p(0)
    rc = create_inst(ctypes.byref(ci), None, ctypes.byref(instance))
    if rc == -9:  # VK_ERROR_INCOMPATIBLE_DRIVER on strict Vulkan 1.0 loaders
        app.apiVersion = 1 << 22
        rc = create_inst(ctypes.byref(ci), None, ctypes.byref(instance))
    if rc != 0 or not instance.value:
        out["error"] = f"vkCreateInstance returned {rc}"
        return out

    try:
        count = ctypes.c_uint32(0)
        rc = enum_devs(instance, ctypes.byref(count), None)
        if rc != 0 or count.value == 0:
            out["error"] = f"vkEnumeratePhysicalDevices count={count.value} rc={rc}"
            return out
        n = min(count.value, 8)
        arr = (ctypes.c_void_p * n)()
        cnt_buf = ctypes.c_uint32(n)
        rc = enum_devs(instance, ctypes.byref(cnt_buf), arr)
        if rc not in (0, 5):  # VK_SUCCESS or VK_INCOMPLETE
            out["error"] = f"vkEnumeratePhysicalDevices failed rc={rc}"
            return out

        props_buf = ctypes.create_string_buffer(2048)
        for idx in range(min(cnt_buf.value, n)):
            get_props(arr[idx], props_buf)
            api_ver, drv_ver, _vendor, _dev_id, dev_type = struct.unpack_from("<5I", props_buf.raw, 0)
            name = props_buf.raw[20:276].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            api_str = f"{(api_ver >> 22) & 0x7F}.{(api_ver >> 12) & 0x3FF}.{api_ver & 0xFFF}"
            drv_ver_str = f"{(drv_ver >> 22) & 0x7F}.{(drv_ver >> 12) & 0x3FF}.{drv_ver & 0xFFF}"
            drv_name = ""
            drv_info = ""
            # Query VkPhysicalDeviceDriverProperties via vkGetPhysicalDeviceProperties2 (Vulkan >= 1.1, LP64).
            if (
                get_props2 is not None
                and api_ver >= ((1 << 22) | (1 << 12))
                and ctypes.sizeof(ctypes.c_void_p) == 8
            ):
                try:
                    drv_props = ctypes.create_string_buffer(544)
                    struct.pack_into("<I4xQ", drv_props, 0, 1000196000, 0)
                    props2 = ctypes.create_string_buffer(2048)
                    struct.pack_into("<I4xQ", props2, 0, 1000059001, ctypes.addressof(drv_props))
                    get_props2(arr[idx], props2)
                    drv_name = drv_props.raw[20:276].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                    drv_info = drv_props.raw[276:532].split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                except Exception:
                    drv_name = ""
                    drv_info = ""
            entry: dict[str, str] = {
                "deviceName": name,
                "apiVersion": api_str,
                "deviceType": _VK_DEVICE_TYPE_NAMES.get(dev_type, str(dev_type)),
                "driverVersion": drv_ver_str,
            }
            if drv_name:
                entry["driverName"] = drv_name
            if drv_info:
                entry["driverInfo"] = drv_info
            out["devices"].append(entry)
    finally:
        destroy_inst(instance, None)
    return out


def _probe_egl_via_cli(timeout_sec: float = 2.5) -> dict[str, Any] | None:
    exe = shutil.which("eglinfo")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-p", "wayland", "-B"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"source": "eglinfo", "ok": False, "error": str(exc)}

    if proc.returncode != 0:
        return {"source": "eglinfo", "ok": False, "error": (proc.stderr or proc.stdout).strip()[:200]}

    info: dict[str, Any] = {"source": "eglinfo", "ok": True, "error": ""}
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if line.startswith("EGL vendor string:"):
            info["vendor"] = line.split(":", 1)[1].strip()
        elif line.startswith("EGL version string:"):
            info["version"] = line.split(":", 1)[1].strip()
        elif "renderer:" in line.lower() and "renderer" not in info:
            info["renderer"] = line.split(":", 1)[1].strip()
    return info


def _probe_egl_via_ctypes() -> dict[str, Any]:
    out: dict[str, Any] = {"source": "ctypes", "ok": False, "error": "", "loader_missing": False}
    egl, err = _load_shared_lib("ORONIX_DOCTOR_LIBEGL", "libEGL.so.1")
    if egl is None:
        out["error"] = err
        out["loader_missing"] = True
        return out

    try:
        get_dpy = egl.eglGetDisplay
        get_dpy.argtypes = [ctypes.c_void_p]
        get_dpy.restype = ctypes.c_void_p

        init_egl = egl.eglInitialize
        init_egl.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        init_egl.restype = ctypes.c_uint

        term_egl = egl.eglTerminate
        term_egl.argtypes = [ctypes.c_void_p]
        term_egl.restype = ctypes.c_uint

        query_str = egl.eglQueryString
        query_str.argtypes = [ctypes.c_void_p, ctypes.c_int]
        query_str.restype = ctypes.c_char_p
    except AttributeError as exc:
        out["error"] = f"missing EGL symbol: {exc}"
        return out

    dpy = get_dpy(None)
    if not dpy:
        out["error"] = "EGL_NO_DISPLAY"
        return out

    major = ctypes.c_int(0)
    minor = ctypes.c_int(0)
    if not init_egl(dpy, ctypes.byref(major), ctypes.byref(minor)):
        out["error"] = "eglInitialize failed (no active display)"
        return out

    try:
        vendor = query_str(dpy, 0x3053)  # EGL_VENDOR
        version = query_str(dpy, 0x3054)  # EGL_VERSION
        out["ok"] = True
        out["vendor"] = vendor.decode("utf-8", errors="replace") if vendor else ""
        out["version"] = version.decode("utf-8", errors="replace") if version else f"{major.value}.{minor.value}"
    finally:
        term_egl(dpy)
    return out


def probe_vulkan_egl() -> ProbeResult:
    """#8 Inspect Vulkan & EGL via vulkaninfo/eglinfo with pure-ctypes fallback (isolated)."""
    t0 = time.monotonic()
    vk = _probe_vulkan_via_cli()
    if vk is None or not vk.get("devices"):
        vk_ct = _probe_vulkan_via_ctypes()
        if vk_ct.get("devices") or vk is None:
            vk = vk_ct

    egl = _probe_egl_via_cli()
    if egl is None or not egl.get("ok"):
        egl_ct = _probe_egl_via_ctypes()
        if egl_ct.get("ok") or egl is None:
            egl = egl_ct

    devices = vk.get("devices", [])
    primary = devices[0] if devices else {}
    dev_name = primary.get("deviceName", "")
    api_ver = primary.get("apiVersion", "")
    dev_type = primary.get("deviceType", "")
    drv_name = primary.get("driverName", "")
    drv_info = primary.get("driverInfo", "")
    drv_ver = primary.get("driverVersion", "")
    is_sw_vk = bool(
        dev_name
        and (
            "llvmpipe" in dev_name.lower()
            or "lavapipe" in dev_name.lower()
            or "swiftshader" in dev_name.lower()
            or "CPU" in dev_type.upper()
        )
    )

    metrics: dict[str, Any] = {
        "vk_source": vk.get("source", ""),
        "vk_device": dev_name,
        "vk_api": api_ver,
        "vk_device_type": dev_type,
        "vk_driver_name": drv_name,
        "vk_driver_info": drv_info,
        "vk_driver_version": drv_ver,
        "vk_device_count": len(devices),
        "vk_software": is_sw_vk,
        "egl_source": egl.get("source", ""),
        "egl_ok": bool(egl.get("ok")),
        "egl_vendor": egl.get("vendor", ""),
        "egl_renderer": egl.get("renderer", ""),
    }
    ms = int((time.monotonic() - t0) * 1000)

    detail_parts = []
    if devices:
        drv_suffix = ""
        if drv_name or drv_info:
            drv_suffix = f" driver={drv_name}" + (f" ({drv_info})" if drv_info else "")
        elif drv_ver:
            drv_suffix = f" driverVer={drv_ver}"
        detail_parts.append(f"vk({vk['source']}): {dev_name} api={api_ver} type={dev_type}{drv_suffix}")
    elif vk.get("error"):
        detail_parts.append(f"vk({vk['source']}): {vk['error']}")
    if egl.get("ok"):
        detail_parts.append(
            f"egl({egl['source']}): {egl.get('renderer') or egl.get('vendor') or 'ok'} {egl.get('version', '')}".strip()
        )
    elif egl.get("error"):
        detail_parts.append(f"egl({egl['source']}): {egl['error']}")
    detail = "; ".join(detail_parts)

    vk_env = (os.environ.get("VK_DRIVER_FILES") or os.environ.get("VK_ICD_FILENAMES") or "").lower()
    expected_hw = any(tok in vk_env for tok in ("freedreno", "turnip", "panfrost", "panvk"))

    if devices:
        if is_sw_vk and expected_hw:
            return ProbeResult(
                id="gpu.vulkan_egl_probe",
                subsystem="gpu",
                status=STATUS_WARN,
                duration_ms=ms,
                summary=f"Hardware ICD configured, but Vulkan fell back to {dev_name}",
                detail=detail,
                remediation_id="gpu_fell_back_llvmpipe",
                remediation_en="VK_DRIVER_FILES points to a hardware driver, yet Vulkan enumerated software llvmpipe; check GPU node permissions and driver variant.",
                remediation_zh="已配置硬件 Vulkan ICD 但实际回落为软件渲染（llvmpipe），请检查 GPU 节点权限与驱动型号匹配。",
                metrics=metrics,
            )
        if is_sw_vk:
            return ProbeResult(
                id="gpu.vulkan_egl_probe",
                subsystem="gpu",
                status=STATUS_INFO,
                duration_ms=ms,
                summary=f"Vulkan software device: {dev_name} (API {api_ver})",
                detail=detail,
                remediation_id="gpu_software_vulkan",
                metrics=metrics,
            )
        return ProbeResult(
            id="gpu.vulkan_egl_probe",
            subsystem="gpu",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"Vulkan {dev_name} (API {api_ver})"
            + (f", EGL {egl.get('renderer') or egl.get('vendor')}" if egl.get("ok") else ""),
            detail=detail,
            remediation_id="ok",
            metrics=metrics,
        )

    if egl.get("ok"):
        return ProbeResult(
            id="gpu.vulkan_egl_probe",
            subsystem="gpu",
            status=STATUS_WARN,
            duration_ms=ms,
            summary=f"EGL ok ({egl.get('renderer') or egl.get('vendor')}), but Vulkan unavailable",
            detail=detail,
            remediation_id="vulkan_unavailable",
            remediation_en="Vulkan failed to initialize while EGL works; verify VK_DRIVER_FILES and Mesa Vulkan loader.",
            remediation_zh="EGL 可用但 Vulkan 初始化失败，请检查 VK_DRIVER_FILES 与 Vulkan Loader。",
            metrics=metrics,
        )

    if not expected_hw and vk.get("loader_missing") and egl.get("loader_missing"):
        return ProbeResult(
            id="gpu.vulkan_egl_probe",
            subsystem="gpu",
            status=STATUS_INFO,
            duration_ms=ms,
            summary="Vulkan/EGL loader libraries not available in current Python environment",
            detail=detail,
            remediation_id="gpu_loader_unavailable",
            metrics=metrics,
        )

    if not expected_hw and not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        return ProbeResult(
            id="gpu.vulkan_egl_probe",
            subsystem="gpu",
            status=STATUS_INFO,
            duration_ms=ms,
            summary="No Vulkan/EGL device available in headless environment",
            detail=detail,
            remediation_id="gpu_headless",
            metrics=metrics,
        )

    return ProbeResult(
        id="gpu.vulkan_egl_probe",
        subsystem="gpu",
        status=STATUS_FAIL,
        duration_ms=ms,
        summary="Neither Vulkan nor EGL initialized",
        detail=detail,
        remediation_id="gpu_vulkan_egl_failed",
        remediation_en="Both Vulkan and EGL failed to initialize; reset GPU driver to default Mesa in Oronix GPU Driver settings.",
        remediation_zh="Vulkan 与 EGL 均初始化失败，请在 Oronix「GPU 驱动」页重置为默认 Mesa 驱动。",
        metrics=metrics,
    )
