"""Janux runtime & kernel compatibility probes (#1-#5)."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import platform
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import time
from typing import Any

from ..schema import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    ProbeResult,
)

# Linux memfd / seal / mmap constants (defined explicitly for Python 3.10-3.14 portability).
MFD_CLOEXEC = 0x0001
MFD_ALLOW_SEALING = 0x0002
F_ADD_SEALS = 1033
F_GET_SEALS = 1034
F_SEAL_SEAL = 0x0001
F_SEAL_SHRINK = 0x0002
F_SEAL_GROW = 0x0004
F_SEAL_WRITE = 0x0008
F_SEAL_FUTURE_WRITE = 0x0010

PROT_READ = 0x1
PROT_WRITE = 0x2
PROT_EXEC = 0x4
MAP_SHARED = 0x01
MAP_PRIVATE = 0x02
MAP_FAILED = ctypes.c_void_p(-1).value

# Linux syscall numbers for set_robust_list / get_robust_list.
_ROBUST_SYSCALLS: dict[str, tuple[int, int]] = {
    "aarch64": (99, 100),
    "arm64": (99, 100),
    "x86_64": (273, 274),
    "amd64": (273, 274),
}


def _page_size() -> int:
    try:
        sz = int(os.sysconf("SC_PAGE_SIZE"))
        return sz if sz > 0 else 4096
    except (ValueError, OSError):
        return 4096


def _errno_name(err: int) -> str:
    return errno.errorcode.get(err, f"ERRNO_{err}")


def _libc_memory_funcs() -> tuple[Any, Any, Any]:
    libc = ctypes.CDLL(None, use_errno=True)

    mmap_fn = libc.mmap
    mmap_fn.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    mmap_fn.restype = ctypes.c_void_p

    mprotect_fn = libc.mprotect
    mprotect_fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    mprotect_fn.restype = ctypes.c_int

    munmap_fn = libc.munmap
    munmap_fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    munmap_fn.restype = ctypes.c_int

    return mmap_fn, mprotect_fn, munmap_fn


def probe_memfd_dup_ro() -> ProbeResult:
    """#1 Verify Firefox >= 155 memfd DupReadOnly + F_SEAL_FUTURE_WRITE invariants (f97b1748)."""
    t0 = time.monotonic()
    metrics: dict[str, Any] = {}
    moz_no_seals_raw = os.environ.get("MOZ_SHM_NO_SEALS")
    moz_no_seals = moz_no_seals_raw is not None and moz_no_seals_raw.strip() not in ("", "0")
    metrics["moz_shm_no_seals"] = moz_no_seals

    page_sz = _page_size()
    metrics["page_size"] = page_sz
    mmap_fn, mprotect_fn, munmap_fn = _libc_memory_funcs()

    mfd = -1
    ro_fd = -1
    ro_addr: int | None = None
    neg_fd = -1
    neg_ro_fd = -1

    try:
        try:
            mfd = os.memfd_create("mozilla-ipc", MFD_CLOEXEC | MFD_ALLOW_SEALING)
        except OSError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            metrics["memfd_errno"] = _errno_name(exc.errno or 0)
            if exc.errno == errno.ENOSYS:
                return ProbeResult(
                    id="janux.memfd_dup_ro",
                    subsystem="janux",
                    status=STATUS_WARN,
                    duration_ms=ms,
                    summary="memfd_create returned ENOSYS (legacy kernel /dev/shm fallback)",
                    detail=f"memfd_create('mozilla-ipc') failed with ENOSYS: {exc}",
                    remediation_id="memfd_legacy_enosys",
                    remediation_en="Kernel lacks memfd/F_SEAL_FUTURE_WRITE; Firefox falls back to /dev/shm.",
                    remediation_zh="内核不支持 memfd 或 F_SEAL_FUTURE_WRITE，Firefox 将退回 /dev/shm 兼容路径。",
                    metrics=metrics,
                )
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"memfd_create failed ({_errno_name(exc.errno or 0)})",
                detail=str(exc),
                remediation_id="memfd_fix_upgrade",
                remediation_en="Upgrade Oronix APK (libjanux.so) with the Firefox >= 155 memfd fix.",
                remediation_zh="请升级包含 Firefox >= 155 memfd 修复的 Oronix APK（libjanux.so）。",
                metrics=metrics,
            )

        os.ftruncate(mfd, page_sz)
        want_seals = F_SEAL_SHRINK | F_SEAL_FUTURE_WRITE
        try:
            fcntl.fcntl(mfd, F_ADD_SEALS, want_seals)
        except OSError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            metrics["add_seals_errno"] = _errno_name(exc.errno or 0)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"F_ADD_SEALS(SHRINK|FUTURE_WRITE) failed ({_errno_name(exc.errno or 0)})",
                detail=str(exc),
                remediation_id="memfd_fix_upgrade",
                remediation_en="Host kernel or janux rejected F_SEAL_FUTURE_WRITE; upgrade Oronix.",
                remediation_zh="宿主机内核或 janux 拒绝 F_SEAL_FUTURE_WRITE，请升级 Oronix。",
                metrics=metrics,
            )

        try:
            ro_fd = os.open(f"/proc/self/fd/{mfd}", os.O_RDONLY | os.O_CLOEXEC)
        except OSError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            metrics["dup_ro_errno"] = _errno_name(exc.errno or 0)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"open(/proc/self/fd/<memfd>, O_RDONLY) failed ({_errno_name(exc.errno or 0)})",
                detail=f"Android SELinux blocks /proc/self/fd memfd open without janux fallback: {exc}",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Upgrade Oronix APK so libjanux.so handles Firefox >= 155 memfd DupReadOnly().",
                remediation_zh="Android SELinux 拦截了 /proc/self/fd memfd 只读打开，请升级 Oronix APK（含 libjanux.so memfd 修复）。",
                metrics=metrics,
            )

        seals = fcntl.fcntl(ro_fd, F_GET_SEALS)
        metrics["seals_hex"] = hex(seals)
        if (seals & want_seals) != want_seals:
            ms = int((time.monotonic() - t0) * 1000)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"F_GET_SEALS missing expected bits (got {hex(seals)})",
                detail=f"Expected mask {hex(want_seals)}, got {hex(seals)}",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Memfd seals did not persist across DupReadOnly(); upgrade Oronix.",
                remediation_zh="只读副本的 memfd seal 位缺失，请升级 Oronix APK。",
                metrics=metrics,
            )

        # Writable MAP_SHARED must be rejected: EPERM under janux dup fallback, EACCES on native O_RDONLY fd.
        ctypes.set_errno(0)
        bad_rw = mmap_fn(None, page_sz, PROT_READ | PROT_WRITE, MAP_SHARED, ro_fd, 0)
        rw_err = ctypes.get_errno()
        if bad_rw is not None and bad_rw != MAP_FAILED:
            munmap_fn(bad_rw, page_sz)
            ms = int((time.monotonic() - t0) * 1000)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary="SECURITY: mmap(PROT_WRITE) on read-only sealed memfd unexpectedly succeeded",
                detail="Sealed memfd allowed writable MAP_SHARED mapping.",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Unset MOZ_SHM_NO_SEALS and upgrade Oronix APK immediately.",
                remediation_zh="已封存的只读 memfd 仍允许可写 mmap，请移除 MOZ_SHM_NO_SEALS 并升级 Oronix。",
                metrics=metrics,
            )
        metrics["mmap_rw_errno"] = _errno_name(rw_err)
        if rw_err not in (errno.EPERM, errno.EACCES):
            ms = int((time.monotonic() - t0) * 1000)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"Unexpected errno on writable mmap: {_errno_name(rw_err)}",
                detail=f"Expected EPERM or EACCES, got {_errno_name(rw_err)}",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Unexpected memfd mmap error; verify kernel and Oronix version.",
                remediation_zh="memfd 可写映射返回异常错误码，请核查内核与 Oronix 版本。",
                metrics=metrics,
            )

        # Read-only MAP_SHARED must succeed, and mprotect(RW) must fail with EACCES.
        ctypes.set_errno(0)
        ro_addr = mmap_fn(None, page_sz, PROT_READ, MAP_SHARED, ro_fd, 0)
        if ro_addr is None or ro_addr == MAP_FAILED:
            err = ctypes.get_errno()
            ro_addr = None
            ms = int((time.monotonic() - t0) * 1000)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"mmap(PROT_READ) on sealed memfd failed ({_errno_name(err)})",
                detail=f"Failed to read-map sealed memfd: {_errno_name(err)}",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Upgrade Oronix APK to restore memfd read-only mapping.",
                remediation_zh="只读映射已封存 memfd 失败，请升级 Oronix APK。",
                metrics=metrics,
            )

        ctypes.set_errno(0)
        mp_rc = mprotect_fn(ro_addr, page_sz, PROT_READ | PROT_WRITE)
        mp_err = ctypes.get_errno()
        metrics["mprotect_rw_errno"] = _errno_name(mp_err) if mp_rc != 0 else "OK"
        if mp_rc == 0 or mp_err != errno.EACCES:
            ms = int((time.monotonic() - t0) * 1000)
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"mprotect(RW) on RO memfd did not return EACCES (rc={mp_rc}, err={_errno_name(mp_err)})",
                detail="Read-only memfd mapping must reject mprotect(PROT_READ|PROT_WRITE) with EACCES.",
                remediation_id="memfd_fix_upgrade",
                remediation_en="Upgrade Oronix APK; read-only memfd protection invariant failed.",
                remediation_zh="只读 memfd 的 mprotect(RW) 防护未返回 EACCES，请升级 Oronix APK。",
                metrics=metrics,
            )

        # Negative control: prefix spoof "mozilla-ipc2".
        # On Android SELinux + janux this returns EACCES; on native desktop Linux the kernel allows it (INFO).
        neg_note = ""
        try:
            neg_fd = os.memfd_create("mozilla-ipc2", MFD_CLOEXEC | MFD_ALLOW_SEALING)
            try:
                neg_ro_fd = os.open(f"/proc/self/fd/{neg_fd}", os.O_RDONLY | os.O_CLOEXEC)
                metrics["neg_prefix_blocked"] = False
                metrics["neg_prefix_status"] = "INFO"
                neg_note = "[INFO] negative control 'mozilla-ipc2' allowed by native Linux kernel"
            except OSError as exc:
                if exc.errno == errno.EACCES:
                    metrics["neg_prefix_blocked"] = True
                    metrics["neg_prefix_status"] = "ENFORCED"
                    neg_note = "negative control 'mozilla-ipc2' rejected with EACCES (janux filter active)"
                else:
                    metrics["neg_prefix_blocked"] = False
                    metrics["neg_prefix_status"] = _errno_name(exc.errno or 0)
                    neg_note = f"negative control 'mozilla-ipc2' returned {_errno_name(exc.errno or 0)}"
        except OSError:
            metrics["neg_prefix_status"] = "SKIP"

        ms = int((time.monotonic() - t0) * 1000)
        detail = (
            f"seals={hex(seals)}, mmap(RW)={metrics['mmap_rw_errno']}, "
            f"mprotect(RW)={metrics['mprotect_rw_errno']}; {neg_note}"
        )
        if moz_no_seals:
            return ProbeResult(
                id="janux.memfd_dup_ro",
                subsystem="janux",
                status=STATUS_WARN,
                duration_ms=ms,
                summary="memfd DupReadOnly works, but MOZ_SHM_NO_SEALS is set",
                detail=detail,
                remediation_id="moz_shm_no_seals_conflict",
                remediation_en="Remove MOZ_SHM_NO_SEALS=1 from instance/app environment; it disables memfd sealing and writes IPC SHM to flash.",
                remediation_zh="请移除环境变量 MOZ_SHM_NO_SEALS=1：该旧绕过会关闭 memfd 封存并导致共享内存写入闪存 /dev/shm，且与新内核 MFD_NOEXEC_SEAL 冲突。",
                metrics=metrics,
            )

        return ProbeResult(
            id="janux.memfd_dup_ro",
            subsystem="janux",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"memfd DupReadOnly ok (seals={hex(seals)}, mmap={metrics['mmap_rw_errno']}, mprotect=EACCES)",
            detail=detail,
            remediation_id="ok",
            metrics=metrics,
        )
    finally:
        if ro_addr is not None and ro_addr != MAP_FAILED:
            munmap_fn(ro_addr, page_sz)
        for fd in (neg_ro_fd, neg_fd, ro_fd, mfd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def probe_robust_list() -> ProbeResult:
    """#2 Verify set_robust_list / get_robust_list round-trip (must run in isolated child)."""
    t0 = time.monotonic()
    arch = platform.machine()
    nrs = _ROBUST_SYSCALLS.get(arch)
    if nrs is None:
        return ProbeResult(
            id="janux.robust_list",
            subsystem="janux",
            status=STATUS_SKIP,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"Unsupported architecture for robust_list probe: {arch}",
            remediation_id="unsupported_arch",
            metrics={"arch": arch},
        )

    nr_set, nr_get = nrs
    head_size = 3 * ctypes.sizeof(ctypes.c_void_p)
    metrics: dict[str, Any] = {"arch": arch, "nr_set": nr_set, "nr_get": nr_get, "head_size": head_size}

    # Separate CDLL instances avoid argtypes aliasing on variadic libc.syscall.
    set_sc = ctypes.CDLL(None, use_errno=True).syscall
    set_sc.argtypes = [ctypes.c_long, ctypes.c_void_p, ctypes.c_size_t]
    set_sc.restype = ctypes.c_long

    get_sc = ctypes.CDLL(None, use_errno=True).syscall
    get_sc.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    get_sc.restype = ctypes.c_long

    orig_head = ctypes.c_void_p(0)
    orig_len = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    rc = get_sc(nr_get, 0, ctypes.byref(orig_head), ctypes.byref(orig_len))
    if rc != 0:
        err = ctypes.get_errno()
        return ProbeResult(
            id="janux.robust_list",
            subsystem="janux",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"get_robust_list failed ({_errno_name(err)})",
            detail=f"syscall({nr_get}, 0, ...) returned {rc} errno={_errno_name(err)}",
            remediation_id="robust_list_failed",
            remediation_en="Android seccomp blocked get_robust_list; upgrade Oronix (libjanux.so).",
            remediation_zh="get_robust_list 系统调用失败，请升级 Oronix APK（libjanux.so）。",
            metrics=metrics,
        )

    restore_len = orig_len.value or head_size
    metrics["orig_len"] = orig_len.value
    custom_head = (ctypes.c_uint64 * 3)()
    custom_addr = ctypes.addressof(custom_head)
    custom_head[0] = custom_addr
    custom_head[1] = (-32) & 0xFFFFFFFFFFFFFFFF
    custom_head[2] = 0

    try:
        # 1. Write non-NULL head and read back.
        ctypes.set_errno(0)
        if set_sc(nr_set, ctypes.c_void_p(custom_addr), head_size) != 0:
            err = ctypes.get_errno()
            return ProbeResult(
                id="janux.robust_list",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"set_robust_list(non-null) failed ({_errno_name(err)})",
                remediation_id="robust_list_failed",
                remediation_en="set_robust_list failed; upgrade Oronix (libjanux.so).",
                remediation_zh="set_robust_list 写入非空指针失败，请升级 Oronix APK。",
                metrics=metrics,
            )

        read_head = ctypes.c_void_p(0)
        read_len = ctypes.c_size_t(0)
        ctypes.set_errno(0)
        if get_sc(nr_get, 0, ctypes.byref(read_head), ctypes.byref(read_len)) != 0:
            err = ctypes.get_errno()
            return ProbeResult(
                id="janux.robust_list",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"get_robust_list after set failed ({_errno_name(err)})",
                remediation_id="robust_list_failed",
                remediation_en="get_robust_list read-back failed.",
                remediation_zh="get_robust_list 读回失败。",
                metrics=metrics,
            )
        if (read_head.value or 0) != custom_addr or read_len.value != head_size:
            return ProbeResult(
                id="janux.robust_list",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="robust_list non-null read-back mismatch",
                detail=f"expected addr={hex(custom_addr)} len={head_size}, got addr={hex(read_head.value or 0)} len={read_len.value}",
                remediation_id="robust_list_failed",
                remediation_en="robust_list pointer did not round-trip accurately.",
                remediation_zh="robust_list 非空地址写回不一致，可能影响 glibc/Steam 线程锁。",
                metrics=metrics,
            )

        # 2. Write NULL head and read back.
        ctypes.set_errno(0)
        if set_sc(nr_set, None, head_size) != 0:
            err = ctypes.get_errno()
            return ProbeResult(
                id="janux.robust_list",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"set_robust_list(NULL) failed ({_errno_name(err)})",
                remediation_id="robust_list_failed",
                remediation_en="Clearing robust_list to NULL failed.",
                remediation_zh="set_robust_list 清零失败。",
                metrics=metrics,
            )

        read_head = ctypes.c_void_p(1)
        read_len = ctypes.c_size_t(0)
        if get_sc(nr_get, 0, ctypes.byref(read_head), ctypes.byref(read_len)) != 0 or (read_head.value or 0) != 0:
            return ProbeResult(
                id="janux.robust_list",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="robust_list NULL read-back mismatch",
                detail=f"got addr={hex(read_head.value or 0)} len={read_len.value}",
                remediation_id="robust_list_failed",
                remediation_en="robust_list NULL reset did not round-trip.",
                remediation_zh="robust_list 置零后读回不为空。",
                metrics=metrics,
            )

        metrics["roundtrip_ok"] = True
        return ProbeResult(
            id="janux.robust_list",
            subsystem="janux",
            status=STATUS_PASS,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"set/get_robust_list round-trip ok ({arch}, len={head_size})",
            remediation_id="ok",
            metrics=metrics,
        )
    finally:
        set_sc(nr_set, orig_head, restore_len)


def probe_pci_proc_net(
    *,
    sys_pci_dir: str = "/sys/bus/pci/devices",
    proc_pci_file: str = "/proc/bus/pci/devices",
    proc_net_tcp_file: str = "/proc/net/tcp",
) -> ProbeResult:
    """#3 Verify /sys/bus/pci/devices, /proc/bus/pci/devices, and /proc/net/tcp (ignoring /dev EACCES)."""
    t0 = time.monotonic()
    metrics: dict[str, Any] = {}
    errors: list[str] = []
    warnings: list[str] = []

    # 1. /sys/bus/pci/devices (empty dir is valid; ENOENT acceptable if kernel lacks PCI; EACCES is a failure).
    try:
        entries = os.listdir(sys_pci_dir)
        metrics["sys_pci_count"] = len(entries)
        metrics["sys_pci_status"] = "ok"
    except FileNotFoundError:
        metrics["sys_pci_count"] = 0
        metrics["sys_pci_status"] = "enoent"
    except OSError as exc:
        metrics["sys_pci_status"] = _errno_name(exc.errno or 0)
        errors.append(f"{sys_pci_dir}: {_errno_name(exc.errno or 0)}")

    # 2. /proc/bus/pci/devices (empty /dev/null fallback is valid).
    try:
        with open(proc_pci_file, "rb") as fh:
            data = fh.read(4096)
        metrics["proc_pci_bytes"] = len(data)
        metrics["proc_pci_status"] = "ok"
    except OSError as exc:
        metrics["proc_pci_status"] = _errno_name(exc.errno or 0)
        errors.append(f"{proc_pci_file}: {_errno_name(exc.errno or 0)}")

    # 3. Bind 127.0.0.1:0 and read /proc/net/tcp.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        metrics["bound_port"] = port
        lo_hex = f"{struct.unpack('=I', socket.inet_aton('127.0.0.1'))[0]:08X}:{port:04X}"
        try:
            with open(proc_net_tcp_file, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read(262144)
            metrics["proc_net_tcp_status"] = "ok"
            found = lo_hex in content.upper()
            metrics["bound_port_visible"] = found
            if not found:
                warnings.append(f"bound socket {lo_hex} not listed in {proc_net_tcp_file}")
        except OSError as exc:
            metrics["proc_net_tcp_status"] = _errno_name(exc.errno or 0)
            errors.append(f"{proc_net_tcp_file}: {_errno_name(exc.errno or 0)}")
    except OSError as exc:
        metrics["bind_errno"] = _errno_name(exc.errno or 0)
        errors.append(f"bind 127.0.0.1:0 failed: {_errno_name(exc.errno or 0)}")
    finally:
        sock.close()

    ms = int((time.monotonic() - t0) * 1000)
    if errors:
        return ProbeResult(
            id="janux.pci_proc_net",
            subsystem="janux",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="PCI/proc/net access denied: " + "; ".join(errors),
            detail="; ".join(errors + warnings),
            remediation_id="janux_procfs_denied",
            remediation_en="Upgrade Oronix APK (libjanux.so) so /sys/bus/pci, /proc/bus/pci, and /proc/net/tcp fallbacks work under Android SELinux.",
            remediation_zh="PCI 或 /proc/net/tcp 节点读取被拒，请升级 Oronix APK 以启用 janux 虚拟 /proc 与 /sys 回退。",
            metrics=metrics,
        )
    if warnings:
        return ProbeResult(
            id="janux.pci_proc_net",
            subsystem="janux",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="/proc/net/tcp readable, but ephemeral loopback socket not listed",
            detail="; ".join(warnings),
            remediation_id="proc_net_tcp_missing_socket",
            remediation_en="/proc/net/tcp did not reflect the bound loopback socket; tools inspecting local ports may see incomplete state.",
            remediation_zh="/proc/net/tcp 可读但未列出临时回环监听端口，部分端口探测工具可能显示不完整。",
            metrics=metrics,
        )
    return ProbeResult(
        id="janux.pci_proc_net",
        subsystem="janux",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"PCI & /proc/net/tcp ok (sys_pci={metrics['sys_pci_status']}, tcp_port_visible=True)",
        remediation_id="ok",
        metrics=metrics,
    )


def probe_execmod(*, temp_dir: str | None = None) -> ProbeResult:
    """#4 Verify CoW-dirtied file-backed MAP_PRIVATE mmap(RW) -> mprotect(RX) (SELinux FILE__EXECMOD)."""
    t0 = time.monotonic()
    page_sz = _page_size()
    mmap_fn, mprotect_fn, munmap_fn = _libc_memory_funcs()
    base_dir = temp_dir or tempfile.gettempdir()
    tmp_path = os.path.join(base_dir, f".oronix-doctor-execmod-{os.getpid()}-{secrets.token_hex(6)}.bin")

    fd = -1
    addr: int | None = None
    try:
        fd = os.open(tmp_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.write(fd, b"\x00" * page_sz)

        ctypes.set_errno(0)
        addr = mmap_fn(None, page_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0)
        if addr is None or addr == MAP_FAILED:
            err = ctypes.get_errno()
            addr = None
            return ProbeResult(
                id="janux.execmod",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"mmap(PROT_READ|PROT_WRITE, MAP_PRIVATE) failed ({_errno_name(err)})",
                remediation_id="janux_execmod_denied",
                remediation_en="File-backed mmap failed in temp directory.",
                remediation_zh="临时目录文件 mmap 失败。",
                metrics={"page_size": page_sz, "mmap_errno": _errno_name(err)},
            )

        # Dirty private file page to trigger CoW (anon_vma) so selinux_file_mprotect checks FILE__EXECMOD.
        ctypes.c_uint8.from_address(addr).value = 0x55

        ctypes.set_errno(0)
        rc = mprotect_fn(addr, page_sz, PROT_READ | PROT_EXEC)
        err = ctypes.get_errno()
        ms = int((time.monotonic() - t0) * 1000)
        if rc != 0:
            return ProbeResult(
                id="janux.execmod",
                subsystem="janux",
                status=STATUS_FAIL,
                duration_ms=ms,
                summary=f"mprotect(PROT_READ|PROT_EXEC) denied ({_errno_name(err)})",
                detail=f"File-backed RX promotion failed with {_errno_name(err)}; SELinux execmod or noexec /tmp may be active.",
                remediation_id="janux_execmod_denied",
                remediation_en="mprotect(RX) failed; check that /tmp is not mounted noexec and Oronix janux execmod handling is active.",
                remediation_zh="文件映射 mprotect(PROT_READ|PROT_EXEC) 被拒（可能受 SELinux execmod 或 noexec /tmp 限制），请检查 Oronix 版本。",
                metrics={"page_size": page_sz, "cow_dirty": True, "mprotect_errno": _errno_name(err)},
            )

        return ProbeResult(
            id="janux.execmod",
            subsystem="janux",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"file-backed CoW mmap(RW) -> mprotect(RX) ok ({page_sz}B)",
            remediation_id="ok",
            metrics={"page_size": page_sz, "cow_dirty": True},
        )
    except OSError as exc:
        return ProbeResult(
            id="janux.execmod",
            subsystem="janux",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"execmod probe I/O error ({_errno_name(exc.errno or 0)})",
            detail=str(exc),
            remediation_id="janux_execmod_denied",
            remediation_en="Could not create temporary test page for execmod check.",
            remediation_zh="无法在临时目录创建 execmod 测试页。",
            metrics={"page_size": page_sz},
        )
    finally:
        if addr is not None and addr != MAP_FAILED:
            munmap_fn(addr, page_sz)
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _read_elf_interp(path: str) -> str:
    """Extract PT_INTERP string from an ELF binary without external tools."""
    try:
        with open(path, "rb") as fh:
            ehdr = fh.read(64)
            if len(ehdr) < 64 or ehdr[:4] != b"\x7fELF" or ehdr[4] != 2:
                return ""
            endian = "<" if ehdr[5] == 1 else ">"
            e_phoff, = struct.unpack_from(endian + "Q", ehdr, 32)
            e_phentsize, e_phnum = struct.unpack_from(endian + "HH", ehdr, 54)
            if e_phentsize < 56 or e_phnum > 128:
                return ""
            fh.seek(e_phoff)
            for _ in range(e_phnum):
                phdr = fh.read(e_phentsize)
                if len(phdr) < 56:
                    break
                p_type, = struct.unpack_from(endian + "I", phdr, 0)
                if p_type == 3:  # PT_INTERP
                    p_offset, = struct.unpack_from(endian + "Q", phdr, 8)
                    p_filesz, = struct.unpack_from(endian + "Q", phdr, 32)
                    if 0 < p_filesz <= 512:
                        fh.seek(p_offset)
                        return fh.read(p_filesz).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                    break
    except OSError:
        return ""
    return ""


def is_oronix_runtime_missing(root_prefix: str = "") -> bool:
    """Return True inside an Oronix Nix rootfs whose pinned graphical runtime base is absent."""
    def _p(rel: str) -> str:
        return os.path.join(root_prefix, rel.lstrip("/")) if root_prefix else rel

    state_dir = _p("/root/.local/state/oronix")
    flake_file = _p("/etc/oronix/flake/flake.nix")
    if not (os.path.isdir(state_dir) or os.path.isfile(flake_file)):
        return False
    return not os.path.isdir(os.path.join(state_dir, "runtime"))


def probe_glibc_identity(*, root_prefix: str = "") -> ProbeResult:
    """#5 Check /etc/os-release, absence of /etc/alpine-release, and glibc ldd/linker identity."""
    t0 = time.monotonic()
    metrics: dict[str, Any] = {}

    def _p(rel: str) -> str:
        return os.path.join(root_prefix, rel.lstrip("/")) if root_prefix else rel

    os_release_path = _p("/etc/os-release")
    alpine_release_path = _p("/etc/alpine-release")
    ldd_path = _p("/usr/bin/ldd")
    if not root_prefix and not os.path.exists(ldd_path):
        found_ldd = shutil.which("ldd")
        if found_ldd:
            ldd_path = found_ldd

    os_info: dict[str, str] = {}
    if os.path.isfile(os_release_path):
        try:
            with open(os_release_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read(8192).splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os_info[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    metrics["os_id"] = os_info.get("ID", "")
    metrics["os_pretty"] = os_info.get("PRETTY_NAME", "")

    alpine_exists = os.path.exists(alpine_release_path)
    metrics["alpine_release_exists"] = alpine_exists

    ldd_head = ""
    ldd_exists = os.path.exists(ldd_path)
    metrics["ldd_exists"] = ldd_exists
    if ldd_exists:
        try:
            with open(ldd_path, "rb") as fh:
                ldd_head = fh.read(4096).decode("utf-8", errors="replace")
        except OSError:
            pass
    ldd_is_musl = "musl" in ldd_head.lower() or "ld-musl" in ldd_head.lower()
    metrics["ldd_is_musl"] = ldd_is_musl

    interp = _read_elf_interp(sys.executable) if not root_prefix else ""
    libc_name, libc_ver = platform.libc_ver() if not root_prefix else ("", "")
    metrics["elf_interp"] = interp
    metrics["libc_ver"] = f"{libc_name} {libc_ver}".strip()

    # Check standard dynamic linkers under root_prefix.
    musl_linkers = []
    glibc_linkers = []
    for cand_dir in (_p("/lib"), _p("/lib64"), _p("/usr/lib")):
        try:
            for name in os.listdir(cand_dir):
                if name.startswith("ld-musl-"):
                    musl_linkers.append(name)
                elif name.startswith("ld-linux"):
                    glibc_linkers.append(name)
        except OSError:
            pass
    metrics["glibc_linkers"] = sorted(set(glibc_linkers))
    metrics["musl_linkers"] = sorted(set(musl_linkers))

    is_musl_interp = "musl" in interp.lower()
    runtime_missing = is_oronix_runtime_missing(root_prefix)
    metrics["oronix_runtime_missing"] = runtime_missing
    ms = int((time.monotonic() - t0) * 1000)

    if (
        ldd_is_musl
        and runtime_missing
        and not alpine_exists
        and not is_musl_interp
        and os_info.get("ID", "").lower() != "alpine"
    ):
        return ProbeResult(
            id="janux.glibc_identity",
            subsystem="janux",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="Oronix graphical base missing (/usr/bin/ldd still uses Stage-0 musl)",
            detail=f"os={metrics['os_pretty'] or 'unknown'}, interp={interp or 'n/a'}, runtime=missing",
            remediation_id="runtime_base_missing",
            remediation_en="Oronix graphical base (/root/.local/state/oronix/runtime) is missing. Open the instance menu (⋯) → Update / Repair Graphical Base, then restart.",
            remediation_zh="当前实例缺少 Oronix 图形底座（/root/.local/state/oronix/runtime），请在实例详情页点右上角「…」→「更新/修复图形底座」，完成后重启实例。",
            metrics=metrics,
        )

    if alpine_exists or ldd_is_musl or is_musl_interp or os_info.get("ID", "").lower() == "alpine":
        reasons = []
        if alpine_exists:
            reasons.append("/etc/alpine-release present")
        if ldd_is_musl:
            reasons.append("ldd references musl")
        if is_musl_interp:
            reasons.append(f"musl ELF interp ({interp})")
        if os_info.get("ID", "").lower() == "alpine":
            reasons.append("os-release ID=alpine")
        return ProbeResult(
            id="janux.glibc_identity",
            subsystem="janux",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="musl/Alpine residue detected: " + ", ".join(reasons),
            detail=f"os={metrics['os_pretty'] or 'unknown'}, interp={interp or 'n/a'}",
            remediation_id="musl_rootfs_residue",
            remediation_en="Detected Alpine/musl residue inside a Nix/glibc instance; recreate or reset the instance rootfs.",
            remediation_zh="检测到残留的 Alpine/musl 文件（/etc/alpine-release 或 musl 链接器），请重建或重置实例 rootfs。",
            metrics=metrics,
        )

    glibc_ok = (
        libc_name.lower() == "glibc"
        or "ld-linux" in interp
        or bool(glibc_linkers)
        or "gnu libc" in ldd_head.lower()
        or "glibc" in ldd_head.lower()
    )
    if not os_info:
        return ProbeResult(
            id="janux.glibc_identity",
            subsystem="janux",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="/etc/os-release missing or unreadable",
            detail=f"libc={metrics['libc_ver'] or 'unknown'}, interp={interp or 'n/a'}",
            remediation_id="os_release_missing",
            remediation_en="/etc/os-release is missing; some desktop apps rely on it for distro detection.",
            remediation_zh="缺少 /etc/os-release 文件，部分桌面软件识别发行版时可能异常。",
            metrics=metrics,
        )

    if not glibc_ok:
        return ProbeResult(
            id="janux.glibc_identity",
            subsystem="janux",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="Could not confirm glibc dynamic linker",
            detail=f"os={metrics['os_pretty']}, ldd_exists={ldd_exists}, interp={interp or 'n/a'}",
            remediation_id="glibc_unconfirmed",
            remediation_en="Unable to confirm glibc dynamic linker; verify instance uses a standard Oronix Nix rootfs.",
            remediation_zh="未能确认 glibc 动态链接器，请核查实例是否为标准 Oronix Nix rootfs。",
            metrics=metrics,
        )

    label = metrics["os_pretty"] or metrics["os_id"] or "Linux"
    libc_label = metrics["libc_ver"] or (glibc_linkers[0] if glibc_linkers else "glibc")
    return ProbeResult(
        id="janux.glibc_identity",
        subsystem="janux",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"{label} ({libc_label}, no Alpine residue)",
        detail=f"interp={interp or 'n/a'}, ldd={ldd_path if ldd_exists else 'missing'}",
        remediation_id="ok",
        metrics=metrics,
    )
