"""Wayland v3 dmabuf & Xwayland display probes (#9-#10)."""

from __future__ import annotations

import os
import socket
import struct
import time
from typing import Any

from ..schema import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    ProbeResult,
)

# Linux DRM modifier constants matching wl_dispatch.c.
DRM_FORMAT_MOD_LINEAR = 0
WLGPU_MOD_QCOM_COMPRESSED = 0x0500000000000001


def _wl_pack_str(text: str) -> bytes:
    raw = text.encode("utf-8") + b"\x00"
    pad = (-len(raw)) & 3
    return struct.pack("=I", len(raw)) + raw + (b"\x00" * pad)


def _wl_pack_msg(obj_id: int, op: int, payload: bytes) -> bytes:
    total = 8 + len(payload)
    return struct.pack("=II", obj_id, (total << 16) | op) + payload


def _wl_unpack_str(payload: bytes, offset: int) -> tuple[str, int]:
    if offset + 4 > len(payload):
        return "", len(payload)
    (slen,) = struct.unpack_from("=I", payload, offset)
    offset += 4
    if slen == 0:
        return "", offset
    padded = (slen + 3) & ~3
    if offset + padded > len(payload):
        return "", len(payload)
    raw = payload[offset : offset + slen]
    if raw.endswith(b"\x00"):
        raw = raw[:-1]
    return raw.decode("utf-8", errors="replace"), offset + padded


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < n:
        part = sock.recv(n - got)
        if not part:
            raise EOFError("socket closed mid-frame")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


def _wl_read_event(sock: socket.socket) -> tuple[int, int, bytes]:
    hdr = _recv_exact(sock, 8)
    obj_id, size_op = struct.unpack("=II", hdr)
    total = size_op >> 16
    op = size_op & 0xFFFF
    if total < 8 or total > 65536:
        raise ValueError(f"invalid Wayland event size: {total}")
    payload = _recv_exact(sock, total - 8) if total > 8 else b""
    return obj_id, op, payload


def _fourcc_label(fmt: int) -> str:
    chars = struct.pack("<I", fmt)
    if all(32 <= b < 127 for b in chars):
        return chars.decode("ascii")
    return f"0x{fmt:08x}"


def probe_wayland_globals_dmabuf(
    *,
    runtime_dir: str | None = None,
    wayland_display: str | None = None,
    timeout_sec: float = 2.0,
) -> ProbeResult:
    """#9 Pure-socket Wayland globals & zwp_linux_dmabuf_v1 (strictly bind ver <= 3)."""
    t0 = time.monotonic()
    rt_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")
    disp = wayland_display if wayland_display is not None else os.environ.get("WAYLAND_DISPLAY", "")

    if not disp:
        default_sock = os.path.join(rt_dir, "wayland-0")
        if os.path.exists(default_sock):
            disp = "wayland-0"
        else:
            return ProbeResult(
                id="wayland.globals_dmabuf",
                subsystem="display",
                status=STATUS_SKIP,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="WAYLAND_DISPLAY not set and no default wayland-0 socket",
                remediation_id="wayland_not_configured",
                remediation_en="Start a GUI session or verify Wayland bridge is running in Oronix.",
                remediation_zh="未设置 WAYLAND_DISPLAY 且未发现默认 wayland-0 套接字。",
                metrics={"wayland_display": ""},
            )

    sock_path = disp if os.path.isabs(disp) else os.path.join(rt_dir, disp)
    metrics: dict[str, Any] = {"socket": sock_path, "wayland_display": disp}

    globals_map: dict[str, tuple[int, int]] = {}
    dmabuf_formats: list[str] = []
    dmabuf_mods: set[int] = set()
    dmabuf_bound_ver = 0

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_sec)
        sock.connect(sock_path)

        # Roundtrip 1: wl_display(1).get_registry(op=1, id=2) + wl_display(1).sync(op=0, cb=3)
        sock.sendall(_wl_pack_msg(1, 1, struct.pack("=I", 2)) + _wl_pack_msg(1, 0, struct.pack("=I", 3)))

        while True:
            obj_id, op, payload = _wl_read_event(sock)
            if obj_id == 1 and op == 0:  # wl_display.error
                err_obj, err_code = struct.unpack_from("=II", payload, 0)
                err_msg, _ = _wl_unpack_str(payload, 8)
                raise RuntimeError(f"wl_display.error(obj={err_obj}, code={err_code}): {err_msg}")
            if obj_id == 2 and op == 0:  # wl_registry.global
                (name,) = struct.unpack_from("=I", payload, 0)
                iface, off = _wl_unpack_str(payload, 4)
                (ver,) = struct.unpack_from("=I", payload, off)
                globals_map[iface] = (name, ver)
            elif obj_id == 3 and op == 0:  # wl_callback.done
                break

        # Roundtrip 2: if zwp_linux_dmabuf_v1 is present, STRICTLY bind min(ver, 3) (never v4 feedback!).
        if "zwp_linux_dmabuf_v1" in globals_map:
            dmabuf_name, dmabuf_adv_ver = globals_map["zwp_linux_dmabuf_v1"]
            dmabuf_bound_ver = min(dmabuf_adv_ver, 3)
            bind_payload = (
                struct.pack("=I", dmabuf_name)
                + _wl_pack_str("zwp_linux_dmabuf_v1")
                + struct.pack("=II", dmabuf_bound_ver, 4)
            )
            sock.sendall(
                _wl_pack_msg(2, 0, bind_payload)  # wl_registry.bind
                + _wl_pack_msg(1, 0, struct.pack("=I", 5))  # wl_display.sync(cb=5)
            )
            seen_fmts: set[str] = set()
            while True:
                obj_id, op, payload = _wl_read_event(sock)
                if obj_id == 1 and op == 0:
                    err_obj, err_code = struct.unpack_from("=II", payload, 0)
                    err_msg, _ = _wl_unpack_str(payload, 8)
                    raise RuntimeError(f"wl_display.error during dmabuf bind ({err_code}): {err_msg}")
                if obj_id == 4 and op == 0 and len(payload) >= 4:  # format
                    (fmt,) = struct.unpack_from("=I", payload, 0)
                    label = _fourcc_label(fmt)
                    if label not in seen_fmts:
                        seen_fmts.add(label)
                        dmabuf_formats.append(label)
                elif obj_id == 4 and op == 1 and len(payload) >= 12:  # modifier
                    fmt, mod_hi, mod_lo = struct.unpack_from("=III", payload, 0)
                    label = _fourcc_label(fmt)
                    if label not in seen_fmts:
                        seen_fmts.add(label)
                        dmabuf_formats.append(label)
                    dmabuf_mods.add((mod_hi << 32) | mod_lo)
                elif obj_id == 5 and op == 0:  # wl_callback.done
                    break
            # Cleanly destroy dmabuf proxy (op=0).
            sock.sendall(_wl_pack_msg(4, 0, b""))
    except (OSError, EOFError, ValueError, RuntimeError, struct.error, IndexError) as exc:
        return ProbeResult(
            id="wayland.globals_dmabuf",
            subsystem="display",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"Wayland handshake failed on {disp}",
            detail=f"{sock_path}: {exc}",
            remediation_id="wayland_connect_failed",
            remediation_en="Wayland compositor socket is unreachable; restart the instance or check Oronix Wayland service logs.",
            remediation_zh="无法连接 Wayland 合成器套接字，请重启实例或在 Oronix 日志页检查 Wayland 服务状态。",
            metrics=metrics,
        )
    finally:
        sock.close()

    has_text_input = (
        "zwp_text_input_manager_v3" in globals_map
        or "zwp_text_input_v3" in globals_map
    )
    has_primary_sel = "zwp_primary_selection_device_manager_v1" in globals_map
    has_ptr_constr = "zwp_pointer_constraints_v1" in globals_map
    has_dmabuf = "zwp_linux_dmabuf_v1" in globals_map
    has_linear = DRM_FORMAT_MOD_LINEAR in dmabuf_mods
    has_ubwc = WLGPU_MOD_QCOM_COMPRESSED in dmabuf_mods
    wl_dmabuf_marker = os.path.exists(os.path.join(rt_dir, "wl-dmabuf"))

    metrics.update(
        {
            "global_count": len(globals_map),
            "dmabuf_available": has_dmabuf,
            "dmabuf_ver": dmabuf_bound_ver,
            "dmabuf_formats": dmabuf_formats,
            "dmabuf_modifiers": [f"0x{m:x}" for m in sorted(dmabuf_mods)],
            "dmabuf_linear": has_linear,
            "dmabuf_ubwc": has_ubwc,
            "has_text_input_v3": has_text_input,
            "has_primary_selection": has_primary_sel,
            "has_pointer_constraints": has_ptr_constr,
        }
    )

    ms = int((time.monotonic() - t0) * 1000)
    detail = (
        f"globals={len(globals_map)}, dmabuf={'v' + str(dmabuf_bound_ver) if has_dmabuf else 'no'}, "
        f"fmts={','.join(dmabuf_formats) or 'none'}, linear={has_linear}, ubwc={has_ubwc}, "
        f"text_input_v3={has_text_input}, primary_sel={has_primary_sel}, ptr_constraints={has_ptr_constr}"
    )

    if "wl_compositor" not in globals_map or "wl_shm" not in globals_map:
        return ProbeResult(
            id="wayland.globals_dmabuf",
            subsystem="display",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="Wayland compositor missing core globals (wl_compositor/wl_shm)",
            detail=detail,
            remediation_id="wayland_missing_core_globals",
            remediation_en="Wayland registry did not advertise wl_compositor/wl_shm; restart the Oronix instance.",
            remediation_zh="Wayland 合成器未广播核心全局对象 wl_compositor/wl_shm，请重启实例。",
            metrics=metrics,
        )

    if wl_dmabuf_marker and not has_dmabuf:
        return ProbeResult(
            id="wayland.globals_dmabuf",
            subsystem="display",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="wl-dmabuf marker exists, but compositor did not advertise zwp_linux_dmabuf_v1",
            detail=detail,
            remediation_id="wayland_dmabuf_mismatch",
            remediation_en="Host Wayland GPU bridge fell back to wl_shm while wl-dmabuf marker is stale; restart the instance.",
            remediation_zh="检测到 wl-dmabuf 标记但合成器未广播 zwp_linux_dmabuf_v1（已回落 wl_shm），请检查 Host GPU 状态或重启实例。",
            metrics=metrics,
        )

    if has_dmabuf:
        return ProbeResult(
            id="wayland.globals_dmabuf",
            subsystem="display",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"Wayland ok: dmabuf v{dmabuf_bound_ver} ({len(dmabuf_formats)} fmts, linear={has_linear}, ubwc={has_ubwc})",
            detail=detail,
            remediation_id="ok",
            metrics=metrics,
        )

    return ProbeResult(
        id="wayland.globals_dmabuf",
        subsystem="display",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"Wayland ok (wl_shm mode, {len(globals_map)} globals, no dmabuf)",
        detail=detail,
        remediation_id="ok",
        metrics=metrics,
    )


def _parse_x11_display_num(display_str: str) -> int | None:
    s = display_str.strip()
    if not s:
        return None
    if ":" not in s:
        return None
    _, rest = s.rsplit(":", 1)
    num_part = rest.split(".", 1)[0]
    if not num_part.isdigit():
        return None
    val = int(num_part)
    return val if 0 <= val <= 65535 else None


def probe_xwayland_display(
    *,
    runtime_dir: str | None = None,
    display_env: str | None = None,
    x11_sock_dir: str = "/tmp/.X11-unix",
    timeout_sec: float = 1.5,
) -> ProbeResult:
    """#10 Check /run/user/0/xwayland-display, $DISPLAY, and 12B X11 setup handshake."""
    t0 = time.monotonic()
    rt_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")
    marker_path = os.path.join(rt_dir, "xwayland-display")
    marker_val = ""
    if os.path.isfile(marker_path):
        try:
            with open(marker_path, "r", encoding="utf-8", errors="replace") as fh:
                marker_val = fh.read(64).strip()
        except OSError:
            pass

    env_val = display_env if display_env is not None else os.environ.get("DISPLAY", "").strip()
    effective_display = env_val or marker_val
    metrics: dict[str, Any] = {
        "display_env": env_val,
        "xwayland_marker": marker_val,
        "effective_display": effective_display,
    }

    if not effective_display:
        return ProbeResult(
            id="xwayland.display",
            subsystem="display",
            status=STATUS_SKIP,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary="No $DISPLAY or xwayland-display marker (Xwayland not started)",
            remediation_id="xwayland_not_configured",
            remediation_en="Xwayland starts on demand when an X11 app runs; no action needed unless X11 apps fail to open.",
            remediation_zh="未检测到 $DISPLAY 或 xwayland-display（若未运行 X11 应用属正常）。",
            metrics=metrics,
        )

    disp_num = _parse_x11_display_num(effective_display)
    if disp_num is None:
        return ProbeResult(
            id="xwayland.display",
            subsystem="display",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"Invalid X11 DISPLAY format: {effective_display}",
            remediation_id="xwayland_invalid_display",
            remediation_en="DISPLAY value is malformed; unset manual overrides and reopen the terminal.",
            remediation_zh="DISPLAY 环境变量格式无效，请清除手动覆写后重开终端。",
            metrics=metrics,
        )

    sock_path = os.path.join(x11_sock_dir, f"X{disp_num}")
    metrics["socket"] = sock_path
    mismatch = bool(marker_val and env_val and _parse_x11_display_num(marker_val) != disp_num)
    metrics["display_mismatch"] = mismatch

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_sec)
        sock.connect(sock_path)
        # 12-byte little-endian X11 initial connection setup request (major=11, minor=0, no auth).
        sock.sendall(b"l\x00\x0b\x00\x00\x00\x00\x00\x00\x00\x00\x00")
        hdr = _recv_exact(sock, 8)
        status_byte, reason_len, proto_maj, proto_min, add_words = struct.unpack("<BBHHH", hdr)
        metrics["x11_status_byte"] = status_byte
        metrics["x11_proto"] = f"{proto_maj}.{proto_min}"

        extra_len = min(add_words * 4, 4096)
        extra = _recv_exact(sock, extra_len) if extra_len > 0 else b""
        ms = int((time.monotonic() - t0) * 1000)

        if status_byte == 1:
            if mismatch:
                return ProbeResult(
                    id="xwayland.display",
                    subsystem="display",
                    status=STATUS_WARN,
                    duration_ms=ms,
                    summary=f"X11 {effective_display} ok, but differs from xwayland-display ({marker_val})",
                    detail=f"socket={sock_path}, proto={proto_maj}.{proto_min}",
                    remediation_id="xwayland_display_mismatch",
                    remediation_en="$DISPLAY differs from /run/user/0/xwayland-display; reopen shell to resync.",
                    remediation_zh="$DISPLAY 与 /run/user/0/xwayland-display 不一致，重开终端即可同步。",
                    metrics=metrics,
                )
            return ProbeResult(
                id="xwayland.display",
                subsystem="display",
                status=STATUS_PASS,
                duration_ms=ms,
                summary=f"X11 handshake ok on {effective_display} (X{proto_maj}.{proto_min})",
                detail=f"socket={sock_path}, marker={marker_val or 'none'}",
                remediation_id="ok",
                metrics=metrics,
            )

        reason = extra[:reason_len].decode("utf-8", errors="replace").strip() if status_byte == 0 else "auth required"
        if status_byte in (0, 2):
            return ProbeResult(
                id="xwayland.display",
                subsystem="display",
                status=STATUS_WARN,
                duration_ms=ms,
                summary=f"X11 server responded status={status_byte} ({reason or 'auth required'})",
                detail=f"socket={sock_path}, reason={reason}",
                remediation_id="x11_auth_required",
                remediation_en="X11 server rejected anonymous handshake (xauth enabled or error); verify XAUTHORITY / Xwayland.",
                remediation_zh="X11 服务器拒绝匿名握手（可能启用了 xauth 鉴权或 Xwayland 异常）。",
                metrics=metrics,
            )
        return ProbeResult(
            id="xwayland.display",
            subsystem="display",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary=f"Unexpected X11 handshake reply byte: {status_byte}",
            detail=f"socket={sock_path}",
            remediation_id="xwayland_connect_failed",
            remediation_en="Xwayland returned a malformed handshake; restart the instance.",
            remediation_zh="Xwayland 握手响应异常，请重启实例。",
            metrics=metrics,
        )
    except (OSError, EOFError, struct.error) as exc:
        return ProbeResult(
            id="xwayland.display",
            subsystem="display",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"X11 socket {sock_path} unreachable",
            detail=str(exc),
            remediation_id="xwayland_connect_failed",
            remediation_en="Could not connect to Xwayland Unix socket; check Xwayland logs or restart the instance.",
            remediation_zh="无法连接 Xwayland 套接字，请在 Oronix 日志页检查 Xwayland 状态或重启实例。",
            metrics=metrics,
        )
    finally:
        sock.close()
