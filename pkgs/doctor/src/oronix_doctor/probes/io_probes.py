"""PulseAudio TCP v21, virtual input/gamepad, and Portal D-Bus probes (#11-#13)."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import math
import os
import re
import shutil
import socket
import struct
import time
from typing import Any
from urllib.parse import unquote

from ..schema import (
    STATUS_FAIL,
    STATUS_INFO,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    ProbeResult,
)
from .janux_probes import is_oronix_runtime_missing

# --- PulseAudio Native Protocol v21 constants (pabridge_priv.h) ---
PA_PROTO_VER = 21
PA_COOKIE_LEN = 256
PA_DESC_BYTES = 20
PA_CHAN_CTRL = 0xFFFFFFFF
PA_INVALID_IDX = 0xFFFFFFFF
PA_VOL_NORM = 0x10000
PA_CMD_ERROR = 0
PA_CMD_REPLY = 2
PA_CMD_CREATE_PLAYBACK_STREAM = 3
PA_CMD_DELETE_PLAYBACK_STREAM = 4
PA_CMD_AUTH = 8
PA_CMD_DRAIN_PLAYBACK_STREAM = 12
PA_CMD_GET_SERVER_INFO = 20
PA_FMT_S16LE = 3

# --- Linux evdev & Gamepad constants (GamepadLogic.java) ---
_EVIOCGNAME_256 = (2 << 30) | (256 << 16) | (ord("E") << 8) | 0x06
_STANDARD_GAMEPAD_KEYS: frozenset[int] = frozenset(
    {
        0x130, 0x131, 0x133, 0x134,  # SOUTH/EAST/NORTH/WEST
        0x136, 0x137, 0x138, 0x139,  # TL/TR/TL2/TR2
        0x13A, 0x13B, 0x13C, 0x13D, 0x13E,  # SELECT/START/MODE/THUMBL/THUMBR
        0x220, 0x221, 0x222, 0x223,  # DPAD UP/DOWN/LEFT/RIGHT
    }
)
_STANDARD_GAMEPAD_AXES: frozenset[int] = frozenset(
    {0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x10, 0x11}
)
_GHOST_NAME_TOKENS = ("uinput-fpc", "goodix", "fpc1020", "fingerprint")
_VINPUT_HINT_TOKENS = ("uinput", "gamepad", "joystick", "controller", "oronix", "vinput")

# --- D-Bus wire v1 constants (DbusCodec.java) ---
_DBUS_TYPE_METHOD_CALL = 1
_DBUS_TYPE_METHOD_RETURN = 2
_DBUS_TYPE_ERROR = 3
_DBUS_HDR_PATH = 1
_DBUS_HDR_INTERFACE = 2
_DBUS_HDR_MEMBER = 3
_DBUS_HDR_ERROR_NAME = 4
_DBUS_HDR_REPLY_SERIAL = 5
_DBUS_HDR_DESTINATION = 6
_DBUS_HDR_SIGNATURE = 8


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < n:
        part = sock.recv(n - got)
        if not part:
            raise EOFError("peer closed connection")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


# ======================== #11 audio.pulse_tcp ========================


def parse_pulse_server(spec: str) -> tuple[str, Any] | None:
    """Parse PULSE_SERVER into ('tcp', (host, port)) or ('unix', path)."""
    s = spec.strip()
    if not s:
        return None
    if s.startswith("unix:"):
        return ("unix", s[5:])
    for prefix in ("tcp:", "tcp4:", "tcp6:"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            break
    if s.startswith("["):
        end = s.find("]")
        if end < 0:
            return None
        host = s[1:end]
        rest = s[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
        else:
            port = 4713
        return ("tcp", (host, port)) if 1 <= port <= 65535 else None
    if ":" in s:
        host, port_s = s.rsplit(":", 1)
        if not host or not port_s.isdigit():
            return None
        port = int(port_s)
        return ("tcp", (host, port)) if 1 <= port <= 65535 else None
    if s.startswith("/"):
        return ("unix", s)
    return ("tcp", (s, 4713))


def _pa_u32(v: int) -> bytes:
    return b"L" + struct.pack(">I", v & 0xFFFFFFFF)


def _pa_u8(v: int) -> bytes:
    return b"B" + bytes([v & 0xFF])


def _pa_arb(data: bytes) -> bytes:
    return b"x" + struct.pack(">I", len(data)) + data


def _pa_frame(payload: bytes, channel: int = PA_CHAN_CTRL) -> bytes:
    return struct.pack(">IIIII", len(payload), channel, 0, 0, 0) + payload


class _PaReader:
    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0

    def _expect(self, tag: int) -> None:
        if self.pos >= len(self.buf) or self.buf[self.pos] != tag:
            raise ValueError(f"unexpected PA tag at offset {self.pos}")
        self.pos += 1

    def u32(self) -> int:
        self._expect(ord("L"))
        if self.pos + 4 > len(self.buf):
            raise ValueError("truncated PA u32")
        (v,) = struct.unpack_from(">I", self.buf, self.pos)
        self.pos += 4
        return v

    def string(self) -> str | None:
        if self.pos >= len(self.buf):
            raise ValueError("truncated PA string")
        tag = self.buf[self.pos]
        self.pos += 1
        if tag == ord("N"):
            return None
        if tag != ord("t"):
            raise ValueError(f"unexpected PA string tag {tag}")
        end = self.buf.find(b"\x00", self.pos)
        if end < 0:
            raise ValueError("unterminated PA string")
        val = self.buf[self.pos : end].decode("utf-8", errors="replace")
        self.pos = end + 1
        return val

    def spec(self) -> tuple[int, int, int]:
        self._expect(ord("a"))
        if self.pos + 6 > len(self.buf):
            raise ValueError("truncated PA spec")
        fmt, ch, rate = struct.unpack_from(">BBI", self.buf, self.pos)
        self.pos += 6
        return fmt, ch, rate


def _pa_read_ctrl_reply(sock: socket.socket, expect_tag: int) -> tuple[int, _PaReader]:
    for _ in range(32):
        hdr = _recv_exact(sock, PA_DESC_BYTES)
        plen, chan, _, _, _ = struct.unpack(">IIIII", hdr)
        if plen > 262144:
            raise ValueError(f"PA frame too large: {plen}")
        body = _recv_exact(sock, plen) if plen else b""
        if chan != PA_CHAN_CTRL:
            continue
        rd = _PaReader(body)
        cmd = rd.u32()
        tag = rd.u32()
        if tag == expect_tag and cmd in (PA_CMD_REPLY, PA_CMD_ERROR):
            return cmd, rd
    raise TimeoutError(f"no PA reply for tag={expect_tag}")


def _resolve_pulse_cookie(explicit_path: str | None = None) -> tuple[bytes | None, str]:
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    elif os.environ.get("PULSE_COOKIE"):
        candidates.append(os.environ["PULSE_COOKIE"])
    else:
        candidates.extend(
            [
                os.path.expanduser("~/.config/pulse/cookie"),
                "/run/user/0/pulse-cookie",
            ]
        )
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read(PA_COOKIE_LEN + 1)
                return raw, path
            except OSError:
                return None, path
    return None, candidates[0] if candidates else ""


def _pa_connect_and_auth(
    server_spec: str,
    cookie: bytes,
    timeout_sec: float,
) -> tuple[socket.socket, int]:
    parsed = parse_pulse_server(server_spec)
    if parsed is None:
        raise ValueError(f"invalid PULSE_SERVER: {server_spec}")
    kind, target = parsed
    if kind == "unix":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_sec)
        sock.connect(target)
    else:
        sock = socket.create_connection(target, timeout=timeout_sec)
        sock.settimeout(timeout_sec)

    try:
        auth_payload = _pa_u32(PA_CMD_AUTH) + _pa_u32(1) + _pa_u32(PA_PROTO_VER) + _pa_arb(cookie)
        sock.sendall(_pa_frame(auth_payload))
        cmd, rd = _pa_read_ctrl_reply(sock, 1)
        if cmd == PA_CMD_ERROR:
            code = rd.u32()
            raise PermissionError(f"PA CMD_AUTH rejected (err={code})")
        server_ver = rd.u32() & 0xFFFF
        return sock, server_ver
    except Exception:
        sock.close()
        raise


def pa_play_beep_tcp(
    *,
    pulse_server: str | None = None,
    pulse_cookie_path: str | None = None,
    duration_sec: float = 0.3,
    freq_hz: float = 440.0,
    timeout_sec: float = 5.0,
) -> tuple[bool, str]:
    """Play a short pure-Python 440Hz sine beep over PulseAudio TCP v21."""
    server_spec = pulse_server if pulse_server is not None else os.environ.get("PULSE_SERVER", "")
    if not server_spec:
        return False, "PULSE_SERVER is not set"
    cookie, cpath = _resolve_pulse_cookie(pulse_cookie_path)
    if not cookie or len(cookie) != PA_COOKIE_LEN:
        return False, f"Invalid PulseAudio cookie ({cpath or 'unset'})"

    rate = 48000
    nframes = max(1, int(rate * duration_sec))
    fade = min(480, nframes // 6)
    samples = bytearray(nframes * 2)
    for i in range(nframes):
        env = 1.0
        if fade > 0:
            if i < fade:
                env = i / fade
            elif i > nframes - fade:
                env = (nframes - i) / fade
        val = int(math.sin(2.0 * math.pi * freq_hz * i / rate) * 7000.0 * env)
        struct.pack_into("<h", samples, i * 2, val)

    sock, ver = _pa_connect_and_auth(server_spec, cookie, timeout_sec)
    try:
        # Build CMD_CREATE_PLAYBACK_STREAM matching pa_cmd.c for negotiated ver (<=21).
        payload = bytearray()
        payload += _pa_u32(PA_CMD_CREATE_PLAYBACK_STREAM) + _pa_u32(2)
        if ver < 13:
            payload += b"t" + b"oronix-doctor\x00"
        payload += b"a" + struct.pack(">BBI", PA_FMT_S16LE, 1, rate)  # spec
        payload += b"m\x01\x00"  # cmap: 1ch mono
        payload += _pa_u32(PA_INVALID_IDX)  # sink_idx
        payload += b"N"  # default sink
        payload += _pa_u32(PA_INVALID_IDX)  # maxlength
        payload += b"0"  # corked = false
        payload += _pa_u32(PA_INVALID_IDX)  # tlength
        payload += _pa_u32(0)  # prebuf = 0
        payload += _pa_u32(PA_INVALID_IDX)  # minreq
        payload += _pa_u32(0)  # syncid
        payload += b"v\x01" + struct.pack(">I", PA_VOL_NORM)  # cvolume
        if ver >= 12:
            payload += b"0000000"
        if ver >= 13:
            payload += b"00PN"  # muted=0, adjust_latency=0, empty proplist
        if ver >= 14:
            payload += b"10"  # vol_set=1, early_requests=0
        if ver >= 15:
            payload += b"000"
        if ver >= 17:
            payload += b"0"
        if ver >= 18:
            payload += b"0"
        if ver >= 21:
            payload += _pa_u8(0)  # n_formats = 0

        sock.sendall(_pa_frame(bytes(payload)))
        cmd, rd = _pa_read_ctrl_reply(sock, 2)
        if cmd == PA_CMD_ERROR:
            return False, f"CMD_CREATE_PLAYBACK_STREAM error={rd.u32()}"
        channel = rd.u32()

        # Stream PCM data in 8 KiB chunks.
        mv = memoryview(samples)
        for off in range(0, len(samples), 8192):
            sock.sendall(_pa_frame(bytes(mv[off : off + 8192]), channel=channel))

        # Drain and delete stream cleanly.
        sock.sendall(_pa_frame(_pa_u32(PA_CMD_DRAIN_PLAYBACK_STREAM) + _pa_u32(3) + _pa_u32(channel)))
        _pa_read_ctrl_reply(sock, 3)
        sock.sendall(_pa_frame(_pa_u32(PA_CMD_DELETE_PLAYBACK_STREAM) + _pa_u32(4) + _pa_u32(channel)))
        _pa_read_ctrl_reply(sock, 4)
        return True, f"Played {duration_sec:.1f}s {int(freq_hz)}Hz tone via PulseAudio v{ver}"
    finally:
        sock.close()


def probe_audio_pulse_tcp(
    *,
    pulse_server: str | None = None,
    pulse_cookie_path: str | None = None,
    timeout_sec: float = 2.0,
) -> ProbeResult:
    """#11 Silently verify PulseAudio TCP v21 AUTH + GET_SERVER_INFO."""
    t0 = time.monotonic()
    server_spec = pulse_server if pulse_server is not None else os.environ.get("PULSE_SERVER", "").strip()
    metrics: dict[str, Any] = {"pulse_server": server_spec}

    if not server_spec:
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_SKIP,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary="PULSE_SERVER is not set",
            remediation_id="pulse_not_configured",
            remediation_en="Audio bridge env PULSE_SERVER is unset; verify Oronix PulseAudio bridge is enabled.",
            remediation_zh="未设置 PULSE_SERVER，若需音频请在 Oronix 中确认音频桥接已开启。",
            metrics=metrics,
        )

    parsed = parse_pulse_server(server_spec)
    if parsed is None:
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"Malformed PULSE_SERVER: {server_spec}",
            remediation_id="pulse_invalid_server",
            remediation_en="PULSE_SERVER format is invalid; expected tcp:127.0.0.1:<port>.",
            remediation_zh="PULSE_SERVER 格式无效，预期为 tcp:127.0.0.1:<port>。",
            metrics=metrics,
        )

    cookie, cpath = _resolve_pulse_cookie(pulse_cookie_path)
    metrics["cookie_len"] = len(cookie) if cookie is not None else 0
    if cookie is None or len(cookie) != PA_COOKIE_LEN:
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"PulseAudio cookie missing or invalid length ({metrics['cookie_len']}B != 256B)",
            detail=f"cookie_path={cpath or 'unset'}",
            remediation_id="pulse_cookie_invalid",
            remediation_en="PulseAudio 256-byte cookie is missing or corrupted; restart the Oronix instance to regenerate it.",
            remediation_zh="PulseAudio 256 字节认证 Cookie 缺失或损坏，请重启实例以重新生成。",
            metrics=metrics,
        )

    sock: socket.socket | None = None
    try:
        sock, server_ver = _pa_connect_and_auth(server_spec, cookie, timeout_sec)
        metrics["proto_ver"] = server_ver

        sock.sendall(_pa_frame(_pa_u32(PA_CMD_GET_SERVER_INFO) + _pa_u32(2)))
        cmd, rd = _pa_read_ctrl_reply(sock, 2)
        if cmd == PA_CMD_ERROR:
            code = rd.u32()
            raise RuntimeError(f"CMD_GET_SERVER_INFO error={code}")

        pkg_name = rd.string() or ""
        pkg_ver = rd.string() or ""
        _user = rd.string()
        _host = rd.string()
        fmt, ch, rate = rd.spec()
        default_sink = rd.string() or ""

        metrics.update(
            {
                "server_name": pkg_name,
                "server_version": pkg_ver,
                "default_sink": default_sink,
                "sample_rate": rate,
                "channels": ch,
                "sample_fmt": fmt,
            }
        )
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_PASS,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"PulseAudio v{server_ver} ok ({pkg_ver or pkg_name}, sink={default_sink or 'default'}, {rate}Hz/{ch}ch)",
            detail=f"server={server_spec}, sink={default_sink}",
            remediation_id="ok",
            metrics=metrics,
        )
    except PermissionError as exc:
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary="PulseAudio cookie authentication rejected",
            detail=str(exc),
            remediation_id="pulse_auth_failed",
            remediation_en="PulseAudio server rejected the cookie; restart the instance so host and guest cookies resync.",
            remediation_zh="PulseAudio 认证被拒（Cookie 不匹配），请重启实例以同步宿主与容器的音频 Cookie。",
            metrics=metrics,
        )
    except (OSError, EOFError, ValueError, RuntimeError, TimeoutError, struct.error, IndexError) as exc:
        return ProbeResult(
            id="audio.pulse_tcp",
            subsystem="io",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary=f"PulseAudio probe failed on {server_spec}",
            detail=str(exc),
            remediation_id="pulse_connect_failed",
            remediation_en="Cannot reach PulseAudio TCP bridge; check Oronix audio service status or restart the instance.",
            remediation_zh="无法连接 PulseAudio 音频桥接服务，请在 Oronix 检查音频服务状态或重启实例。",
            metrics=metrics,
        )
    finally:
        if sock is not None:
            sock.close()


# ======================== #12 input.vinput_devices ========================


def _parse_sysfs_bitmap(text: str, word_bits: int | None = None) -> set[int]:
    """Parse Linux sysfs capability bitmap (space-separated hex ulongs, MSB word first)."""
    bits_per_word = word_bits or (ctypes.sizeof(ctypes.c_ulong) * 8)
    words = [int(tok, 16) for tok in text.strip().split() if tok]
    bits: set[int] = set()
    n = len(words)
    for idx, val in enumerate(words):
        base = (n - 1 - idx) * bits_per_word
        b = 0
        while val:
            if val & 1:
                bits.add(base + b)
            val >>= 1
            b += 1
    return bits


def _ioctl_eviocgname(dev_path: str) -> str:
    fd = -1
    try:
        fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        buf = bytearray(256)
        fcntl.ioctl(fd, _EVIOCGNAME_256, buf, True)
        return bytes(buf).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def probe_input_vinput_devices(
    *,
    sys_input_dir: str = "/sys/class/input",
    dev_input_dir: str = "/dev/input",
) -> ProbeResult:
    """#12 Scan virtual input/event devices and detect uinput-fpc/goodix ghost gamepads."""
    t0 = time.monotonic()
    devices: list[dict[str, Any]] = []
    ghosts: list[dict[str, Any]] = []
    valid_gamepads: list[dict[str, Any]] = []

    event_names: list[str] = []
    try:
        for entry in os.listdir(sys_input_dir):
            if re.fullmatch(r"event\d+", entry):
                event_names.append(entry)
    except OSError:
        pass
    event_names.sort(key=lambda s: int(s[5:]))

    for ev in event_names:
        dev_dir = os.path.join(sys_input_dir, ev, "device")
        sys_name = ""
        key_raw = ""
        abs_raw = ""
        try:
            with open(os.path.join(dev_dir, "name"), "r", encoding="utf-8", errors="replace") as fh:
                sys_name = fh.read(256).strip()
        except OSError:
            pass
        try:
            with open(os.path.join(dev_dir, "capabilities", "key"), "r", encoding="utf-8", errors="replace") as fh:
                key_raw = fh.read(4096).strip()
        except OSError:
            pass
        try:
            with open(os.path.join(dev_dir, "capabilities", "abs"), "r", encoding="utf-8", errors="replace") as fh:
                abs_raw = fh.read(4096).strip()
        except OSError:
            pass

        ioctl_name = _ioctl_eviocgname(os.path.join(dev_input_dir, ev))
        name = ioctl_name or sys_name or ev

        try:
            key_bits = _parse_sysfs_bitmap(key_raw)
        except ValueError:
            key_bits = set()
        try:
            abs_bits = _parse_sysfs_bitmap(abs_raw)
        except ValueError:
            abs_bits = set()

        gp_keys = sorted(key_bits & _STANDARD_GAMEPAD_KEYS)
        gp_axes = sorted(abs_bits & _STANDARD_GAMEPAD_AXES)
        low_name = name.lower()

        is_ghost_name = any(tok in low_name for tok in _GHOST_NAME_TOKENS)
        is_vinput_like = any(tok in low_name for tok in _VINPUT_HINT_TOKENS)
        has_no_axes = len(gp_axes) == 0

        # Flag fingerprint/uinput ghost devices, virtual-input-named axisless nodes, or nodes with
        # a single stray gamepad button (without flagging switches/jacks that expose key=0, abs=0).
        is_ghost = bool(
            is_ghost_name
            or (has_no_axes and 0 < len(gp_keys) < 2)
            or (has_no_axes and len(gp_keys) == 0 and is_vinput_like)
        )
        # Tablets/touchscreens expose ABS_X/ABS_Y with 0 gamepad buttons, so require >=2 gamepad keys.
        is_gamepad = not is_ghost and (
            (len(gp_axes) >= 2 and len(gp_keys) >= 2) or len(gp_keys) >= 4
        )

        rec = {
            "event": ev,
            "name": name,
            "gp_keys": len(gp_keys),
            "gp_axes": len(gp_axes),
            "ghost": is_ghost,
            "gamepad": is_gamepad,
        }
        devices.append(rec)
        if is_ghost:
            ghosts.append(rec)
        elif is_gamepad:
            valid_gamepads.append(rec)

    ms = int((time.monotonic() - t0) * 1000)
    metrics: dict[str, Any] = {
        "event_count": len(devices),
        "gamepad_count": len(valid_gamepads),
        "ghost_count": len(ghosts),
        "devices": devices[:16],
    }

    if ghosts:
        names = ", ".join(f"{g['event']}({g['name']}, keys={g['gp_keys']}, axes={g['gp_axes']})" for g in ghosts[:4])
        return ProbeResult(
            id="input.vinput_devices",
            subsystem="io",
            status=STATUS_WARN,
            duration_ms=ms,
            summary=f"Ghost gamepad/sensor device detected: {names}",
            detail=f"total_events={len(devices)}, valid_gamepads={len(valid_gamepads)}, ghosts={names}",
            remediation_id="uinput_fpc_ghost",
            remediation_en="A fingerprint/virtual input node (e.g. uinput-fpc/goodix) is misdetected as a ghost gamepad; ignore or disable virtual gamepad passthrough if unneeded.",
            remediation_zh="检测到疑似指纹或无轴幽灵手柄设备（如 uinput-fpc/goodix），可能导致软件误识别已连接手柄；无需手柄时可在 Oronix 设置中关闭虚拟手柄。",
            metrics=metrics,
        )

    if valid_gamepads:
        names = ", ".join(f"{g['event']}({g['name']})" for g in valid_gamepads[:4])
        return ProbeResult(
            id="input.vinput_devices",
            subsystem="io",
            status=STATUS_PASS,
            duration_ms=ms,
            summary=f"{len(valid_gamepads)} gamepad(s) ok: {names}",
            detail=f"total_events={len(devices)}",
            remediation_id="ok",
            metrics=metrics,
        )

    return ProbeResult(
        id="input.vinput_devices",
        subsystem="io",
        status=STATUS_INFO,
        duration_ms=ms,
        summary=f"No virtual gamepads detected ({len(devices)} input event node(s) scanned)",
        remediation_id="input_no_gamepads",
        metrics=metrics,
    )


# ======================== #13 portal.dbus_chooser ========================


def parse_dbus_unix_address(address: str) -> str | None:
    """Extract Unix socket path (or abstract '@...' -> '\\0...') from DBUS_SESSION_BUS_ADDRESS."""
    for part in address.split(";"):
        part = part.strip()
        if not part.startswith("unix:"):
            continue
        params = part[5:]
        for kv in params.split(","):
            if "=" not in kv:
                continue
            k, v = kv.split("=", 1)
            k = k.strip()
            v = unquote(v.strip())
            if k == "path" and v:
                return v
            if k == "abstract" and v:
                return "\x00" + v
    return None


def _dbus_align(buf: bytearray, alignment: int) -> None:
    rem = len(buf) & (alignment - 1)
    if rem:
        buf.extend(b"\x00" * (alignment - rem))


def _dbus_write_str(buf: bytearray, text: str) -> None:
    _dbus_align(buf, 4)
    raw = text.encode("utf-8")
    buf.extend(struct.pack("<I", len(raw)))
    buf.extend(raw)
    buf.append(0)


def _dbus_write_sig(buf: bytearray, sig: str) -> None:
    raw = sig.encode("ascii")
    buf.append(len(raw))
    buf.extend(raw)
    buf.append(0)


def _dbus_build_call(
    serial: int,
    *,
    dest: str,
    path: str,
    iface: str,
    member: str,
    body_sig: str = "",
    body: bytes = b"",
) -> bytes:
    fields = bytearray()
    for code, sig, val in (
        (_DBUS_HDR_PATH, "o", path),
        (_DBUS_HDR_INTERFACE, "s", iface),
        (_DBUS_HDR_MEMBER, "s", member),
        (_DBUS_HDR_DESTINATION, "s", dest),
    ):
        _dbus_align(fields, 8)
        fields.append(code)
        _dbus_write_sig(fields, sig)
        _dbus_write_str(fields, val)
    if body_sig:
        _dbus_align(fields, 8)
        fields.append(_DBUS_HDR_SIGNATURE)
        _dbus_write_sig(fields, "g")
        _dbus_write_sig(fields, body_sig)

    msg = bytearray()
    msg.extend(b"l")
    msg.extend(bytes([_DBUS_TYPE_METHOD_CALL, 0, 1]))
    msg.extend(struct.pack("<III", len(body), serial, len(fields)))
    msg.extend(fields)
    _dbus_align(msg, 8)
    msg.extend(body)
    return bytes(msg)


def _dbus_read_line(sock: socket.socket, max_len: int = 1024) -> str:
    data = bytearray()
    while len(data) < max_len:
        ch = sock.recv(1)
        if not ch:
            raise EOFError("EOF during D-Bus SASL")
        data.extend(ch)
        if data.endswith(b"\r\n"):
            return data[:-2].decode("ascii", errors="replace")
    raise ValueError("D-Bus SASL line too long")


def _dbus_read_message(sock: socket.socket) -> dict[str, Any]:
    hdr = _recv_exact(sock, 16)
    endian = "<" if hdr[0] == ord("l") else (">" if hdr[0] == ord("B") else "")
    if not endian:
        raise ValueError(f"invalid D-Bus endian byte: {hdr[0]}")
    msg_type = hdr[1]
    body_len, serial, fields_len = struct.unpack_from(endian + "III", hdr, 4)
    if fields_len > 65536 or body_len > 262144:
        raise ValueError(f"D-Bus message too large: fields={fields_len} body={body_len}")
    pad = (8 - (fields_len & 7)) & 7
    fields_buf = _recv_exact(sock, fields_len + pad)
    body = _recv_exact(sock, body_len) if body_len > 0 else b""

    reply_serial = 0
    error_name = ""
    pos = 0
    while pos < fields_len:
        rem = pos & 7
        if rem:
            pos += 8 - rem
        if pos >= fields_len:
            break
        code = fields_buf[pos]
        pos += 1
        sig_len = fields_buf[pos]
        pos += 1
        sig = fields_buf[pos : pos + sig_len].decode("ascii", errors="replace")
        pos += sig_len + 1
        if sig in ("s", "o"):
            rem4 = pos & 3
            if rem4:
                pos += 4 - rem4
            (slen,) = struct.unpack_from(endian + "I", fields_buf, pos)
            pos += 4
            sval = fields_buf[pos : pos + slen].decode("utf-8", errors="replace")
            pos += slen + 1
            if code == _DBUS_HDR_ERROR_NAME:
                error_name = sval
        elif sig == "g":
            glen = fields_buf[pos]
            pos += 1 + glen + 1
        elif sig in ("u", "i", "h", "b"):
            rem4 = pos & 3
            if rem4:
                pos += 4 - rem4
            (uval,) = struct.unpack_from(endian + "I", fields_buf, pos)
            pos += 4
            if code == _DBUS_HDR_REPLY_SERIAL:
                reply_serial = uval
        else:
            break

    return {
        "type": msg_type,
        "endian": endian,
        "serial": serial,
        "reply_serial": reply_serial,
        "error_name": error_name,
        "body": body,
    }


def _dbus_wait_reply(sock: socket.socket, serial: int) -> dict[str, Any]:
    for _ in range(32):
        msg = _dbus_read_message(sock)
        if msg["reply_serial"] == serial:
            if msg["type"] == _DBUS_TYPE_ERROR:
                raise RuntimeError(f"D-Bus error: {msg['error_name']}")
            if msg["type"] == _DBUS_TYPE_METHOD_RETURN:
                return msg
    raise TimeoutError(f"no D-Bus reply for serial={serial}")


def probe_portal_dbus_chooser(
    *,
    dbus_address: str | None = None,
    runtime_dir: str | None = None,
    timeout_sec: float = 2.0,
    root_prefix: str = "",
) -> ProbeResult:
    """#13 Verify D-Bus session bus, org.freedesktop.portal.Desktop, and chooser/xdg-open tools."""
    t0 = time.monotonic()
    rt_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")
    raw_addr = dbus_address if dbus_address is not None else (
        os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={rt_dir}/bus"
    )
    sock_target = parse_dbus_unix_address(raw_addr)

    zenity_path = shutil.which("zenity")
    kdialog_path = shutil.which("kdialog")
    android_chooser = os.path.exists(os.path.join(rt_dir, "portal-use-android-filechooser"))
    xdg_open_shim = os.path.join(rt_dir, "bin", "xdg-open")
    xdg_open_shim_ok = os.path.isfile(xdg_open_shim) and os.access(xdg_open_shim, os.X_OK)
    xdg_open_any = xdg_open_shim_ok or bool(shutil.which("xdg-open"))

    metrics: dict[str, Any] = {
        "dbus_address": raw_addr,
        "portal_owned": False,
        "unique_name": "",
        "has_zenity": bool(zenity_path),
        "has_kdialog": bool(kdialog_path),
        "android_filechooser": android_chooser,
        "xdg_open_shim_ok": xdg_open_shim_ok,
    }

    if not sock_target:
        return ProbeResult(
            id="portal.dbus_chooser",
            subsystem="portal",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary="DBUS_SESSION_BUS_ADDRESS has no Unix socket path",
            detail=f"addr={raw_addr}",
            remediation_id="portal_dbus_down",
            remediation_en="Session D-Bus address is invalid; restart the Oronix instance.",
            remediation_zh="DBUS_SESSION_BUS_ADDRESS 未包含有效的 Unix 套接字路径，请重启实例。",
            metrics=metrics,
        )

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_sec)
        sock.connect(sock_target)

        # SASL EXTERNAL authentication matching PortalDbusSession.java.
        uid_hex = str(os.geteuid()).encode("ascii").hex().upper()
        sock.sendall(b"\x00AUTH EXTERNAL " + uid_hex.encode("ascii") + b"\r\n")
        auth_resp = _dbus_read_line(sock)
        if not auth_resp.startswith("OK "):
            raise PermissionError(f"D-Bus SASL rejected: {auth_resp}")
        sock.sendall(b"BEGIN\r\n")

        # 1. org.freedesktop.DBus.Hello
        sock.sendall(
            _dbus_build_call(
                1,
                dest="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                iface="org.freedesktop.DBus",
                member="Hello",
            )
        )
        hello_reply = _dbus_wait_reply(sock, 1)
        if len(hello_reply["body"]) >= 4:
            (ulen,) = struct.unpack_from(hello_reply["endian"] + "I", hello_reply["body"], 0)
            metrics["unique_name"] = hello_reply["body"][4 : 4 + ulen].decode("utf-8", errors="replace")

        # 2. org.freedesktop.DBus.NameHasOwner("org.freedesktop.portal.Desktop")
        body = bytearray()
        _dbus_write_str(body, "org.freedesktop.portal.Desktop")
        sock.sendall(
            _dbus_build_call(
                2,
                dest="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                iface="org.freedesktop.DBus",
                member="NameHasOwner",
                body_sig="s",
                body=bytes(body),
            )
        )
        owner_reply = _dbus_wait_reply(sock, 2)
        if len(owner_reply["body"]) < 4:
            raise ValueError("truncated NameHasOwner reply")
        (owned_val,) = struct.unpack_from(owner_reply["endian"] + "I", owner_reply["body"], 0)
        portal_owned = owned_val == 1
        metrics["portal_owned"] = portal_owned
    except (OSError, EOFError, ValueError, PermissionError, RuntimeError, TimeoutError, struct.error, IndexError) as exc:
        enoent = isinstance(exc, FileNotFoundError) or (isinstance(exc, OSError) and exc.errno == errno.ENOENT)
        if enoent and is_oronix_runtime_missing(root_prefix):
            metrics["oronix_runtime_missing"] = True
            return ProbeResult(
                id="portal.dbus_chooser",
                subsystem="portal",
                status=STATUS_FAIL,
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary="Oronix graphical base missing (dbus-daemon / Portal not started)",
                detail=f"addr={raw_addr}; runtime=missing; {exc}",
                remediation_id="runtime_base_missing",
                remediation_en="Oronix graphical base (/root/.local/state/oronix/runtime) is missing, so D-Bus and Portal cannot start. Open instance menu (⋯) → Update / Repair Graphical Base, then restart.",
                remediation_zh="当前实例缺少 Oronix 图形底座（/root/.local/state/oronix/runtime），导致 D-Bus 与 Portal 未启动；请在实例详情页点右上角「…」→「更新/修复图形底座」，完成后重启实例。",
                metrics=metrics,
            )
        return ProbeResult(
            id="portal.dbus_chooser",
            subsystem="portal",
            status=STATUS_FAIL,
            duration_ms=int((time.monotonic() - t0) * 1000),
            summary="Session D-Bus / Portal bridge unreachable",
            detail=f"addr={raw_addr}; {exc}",
            remediation_id="portal_dbus_down",
            remediation_en="Session D-Bus is unreachable; xdg-open and Android file chooser will not work. Check Oronix portal logs or restart the instance.",
            remediation_zh="会话 D-Bus / Portal 桥接不可达，xdg-open 与系统文件选择器将不可用；请检查 Oronix 日志或重启实例。",
            metrics=metrics,
        )
    finally:
        sock.close()

    ms = int((time.monotonic() - t0) * 1000)
    detail = (
        f"bus={metrics['unique_name'] or 'ok'}, portal_owned={portal_owned}, "
        f"xdg_open_shim={xdg_open_shim_ok}, android_chooser={android_chooser}, "
        f"zenity={bool(zenity_path)}, kdialog={bool(kdialog_path)}"
    )

    if not portal_owned:
        return ProbeResult(
            id="portal.dbus_chooser",
            subsystem="portal",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="D-Bus is up, but org.freedesktop.portal.Desktop has no owner",
            detail=detail,
            remediation_id="portal_owner_missing",
            remediation_en="D-Bus is running without the Oronix Portal bridge owning org.freedesktop.portal.Desktop; restart the instance.",
            remediation_zh="D-Bus 已运行但 org.freedesktop.portal.Desktop 未注册，请检查 Oronix Portal 服务或重启实例。",
            metrics=metrics,
        )

    if not xdg_open_any:
        return ProbeResult(
            id="portal.dbus_chooser",
            subsystem="portal",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="Portal active on D-Bus, but xdg-open shim is missing",
            detail=detail,
            remediation_id="portal_xdg_open_missing",
            remediation_en="org.freedesktop.portal.Desktop is active, but /run/user/0/bin/xdg-open is missing; URL launch may fail.",
            remediation_zh="Portal 已就绪，但缺少 /run/user/0/bin/xdg-open，自动打开浏览器链接可能失败。",
            metrics=metrics,
        )

    return ProbeResult(
        id="portal.dbus_chooser",
        subsystem="portal",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"Portal D-Bus ok (owner=True, xdg_open={'shim' if xdg_open_shim_ok else 'sys'}, android_chooser={android_chooser})",
        detail=detail,
        remediation_id="ok",
        metrics=metrics,
    )
