"""Probe scheduler with serial subprocess isolation, host-facts reader, artifacts, and lab runner."""

from __future__ import annotations

import io
import json
import math
import os
import platform
import resource
import secrets
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
import wave
from datetime import datetime, timezone
from typing import Any

from . import DOCTOR_VERSION, SCHEMA_VERSION
from .fingerprint import compute_fingerprint
from .probes import PROBE_REGISTRY
from .probes.io_probes import pa_play_beep_tcp
from .redact import redact_text, redact_value
from .schema import (
    ALL_PROBE_IDS,
    ISOLATED_PROBE_IDS,
    LAB_TESTS,
    MAX_DETAIL_CHARS,
    PROBE_SUBSYSTEM,
    PROFILES,
    STATUS_FAIL,
    STATUS_INFO,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    VALID_STATUSES,
    DoctorReport,
    ProbeResult,
)

MAX_HOST_FACTS_BYTES = 16 * 1024
MAX_TEXT_REPORT_BYTES = 8 * 1024
MAX_BRIDGE_JSON_BYTES = 12 * 1024
MAX_LAB_OUTPUT_CHARS = 2048

# Phase D2 Host -> Guest non-sensitive allowlist (CONTRACT_DOCTOR_D2 §4.2).
HOST_FACTS_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schemaVersion",
        "appVersion",
        "buildType",
        "sdkInt",
        "socModel",
        "gpuRenderer",
        "hostGpuMode",
        "waylandGpuMode",
        "waylandGpuLabel",
        "hostTurnipBlocked",
        "hostSysVkBlocked",
        "sysVkProbeSummary",
        "phantomRisk",
        "batteryOptIgnored",
        "zinkEnabled",
        "compatSandbox",
        "diagUploadConfigured",
    }
)

_RUNTIME_DIR_INPROC_PROBES: frozenset[str] = frozenset(
    {"wayland.globals_dmabuf", "xwayland.display", "portal.dbus_chooser"}
)


def _sanitize_result(res: ProbeResult) -> ProbeResult:
    status = res.status if res.status in VALID_STATUSES else STATUS_FAIL
    return ProbeResult(
        id=str(res.id),
        subsystem=str(res.subsystem or PROBE_SUBSYSTEM.get(res.id, "env")),
        status=status,
        duration_ms=max(0, int(res.duration_ms)),
        summary=redact_text(str(res.summary), single_line=True)[:256],
        detail=redact_text(str(res.detail))[:MAX_DETAIL_CHARS],
        remediation_id=str(res.remediation_id or "ok"),
        remediation_en=redact_text(str(res.remediation_en), single_line=True)[:320],
        remediation_zh=redact_text(str(res.remediation_zh), single_line=True)[:320],
        metrics=redact_value(res.metrics) if isinstance(res.metrics, dict) else {},
    )


def _signal_name(sig_num: int) -> str:
    try:
        return signal.Signals(sig_num).name
    except ValueError:
        return f"SIG{sig_num}"


def _signal_failure_result(probe_id: str, sig_num: int, elapsed_ms: int, stderr_tail: str) -> ProbeResult:
    sig_name = _signal_name(sig_num)
    subsystem = PROBE_SUBSYSTEM.get(probe_id, "env")
    metrics: dict[str, Any] = {"signal": sig_num, "signal_name": sig_name}

    if probe_id == "gpu.icd_zink_shim" and sig_num == signal.SIGSEGV:
        rem_id = "zinkkopper_relr_crash"
        rem_en = (
            "libzinkkopper.so crashed with SIGSEGV during RTLD_NOW load (possible RELR relocation regression); "
            "disable Zink in Oronix Settings and update the Oronix APK."
        )
        rem_zh = (
            "加载 libzinkkopper.so 时触发 SIGSEGV（疑似 RELR 重定位或 ABI 回归），"
            "请先在 Oronix 设置中关闭 Zink 并升级 APK。"
        )
    elif probe_id == "janux.robust_list" and sig_num == getattr(signal, "SIGSYS", 31):
        rem_id = "robust_list_sigsys"
        rem_en = (
            "robust_list syscall triggered SIGSYS from Android Zygote seccomp; "
            "upgrade Oronix APK (libjanux.so) with robust_list SIGSYS fallback."
        )
        rem_zh = (
            "robust_list 系统调用触发 Android Zygote seccomp SIGSYS 终止，"
            "请升级包含 robust_list 回退的 Oronix APK（libjanux.so）。"
        )
    elif probe_id == "janux.memfd_dup_ro":
        rem_id = "memfd_fix_upgrade"
        rem_en = f"memfd probe child terminated by {sig_name}; upgrade Oronix APK (libjanux.so)."
        rem_zh = f"memfd 探测子进程因 {sig_name} 异常终止，请升级 Oronix APK（libjanux.so）。"
    else:
        rem_id = f"probe_signal_{sig_num}"
        rem_en = (
            f"Isolated probe crashed with {sig_name} (-{sig_num}); check native driver/library compatibility "
            "or reset GPU driver to default Mesa."
        )
        rem_zh = (
            f"隔离探针子进程收到 {sig_name} (-{sig_num}) 崩溃；"
            "请检查对应原生驱动/动态库兼容性，或在设置中重置为默认 Mesa。"
        )

    detail = f"child terminated by signal {sig_name} (returncode=-{sig_num})"
    if stderr_tail:
        detail = f"{detail}; stderr: {stderr_tail}"
    return _sanitize_result(
        ProbeResult(
            id=probe_id,
            subsystem=subsystem,
            status=STATUS_FAIL,
            duration_ms=elapsed_ms,
            summary=f"Isolated probe crashed with {sig_name} (-{sig_num})",
            detail=detail,
            remediation_id=rem_id,
            remediation_en=rem_en,
            remediation_zh=rem_zh,
            metrics=metrics,
        )
    )


def run_probe_child(probe_id: str) -> dict[str, Any]:
    """Execute a single probe and return ProbeResult.to_dict(); never raises uncaught exceptions."""
    t0 = time.monotonic()
    fn = PROBE_REGISTRY.get(probe_id)
    if fn is None:
        return _sanitize_result(
            ProbeResult(
                id=str(probe_id),
                subsystem="env",
                status=STATUS_FAIL,
                duration_ms=0,
                summary=f"Unknown probe ID: {probe_id}",
                remediation_id="unknown_probe",
                remediation_en="Requested probe ID is not in the frozen allowlist.",
                remediation_zh="请求的探针 ID 不在冻结白名单内。",
            )
        ).to_dict()

    try:
        res = fn()
        if not isinstance(res, ProbeResult):
            raise TypeError(f"probe returned {type(res).__name__}")
        return _sanitize_result(res).to_dict()
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return _sanitize_result(
            ProbeResult(
                id=probe_id,
                subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
                status=STATUS_FAIL,
                duration_ms=elapsed_ms,
                summary=f"Probe raised {type(exc).__name__}: {exc}",
                detail=f"{type(exc).__name__}: {exc}",
                remediation_id="probe_exception",
                remediation_en="Unexpected error inside probe; include this report when filing an issue.",
                remediation_zh="探针执行出现未预期异常，反馈问题时请附上本报告。",
            )
        ).to_dict()


def _build_child_env(runtime_dir: str | None) -> dict[str, str]:
    env = os.environ.copy()
    pkg_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cur_pp = env.get("PYTHONPATH", "")
    parts = [p for p in cur_pp.split(os.pathsep) if p]
    if pkg_src not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_src] + parts) if parts else pkg_src
    if runtime_dir is not None:
        env["XDG_RUNTIME_DIR"] = runtime_dir
    return env


def _run_isolated_probe(
    probe_id: str,
    *,
    timeout_sec: float,
    python_exe: str | None,
    runtime_dir: str | None,
) -> ProbeResult:
    t0 = time.monotonic()
    exe = python_exe or sys.executable
    cmd = [exe, "-m", "oronix_doctor.engine", "--probe-child", probe_id]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_build_child_env(runtime_dir),
        )
    except subprocess.TimeoutExpired:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return _sanitize_result(
            ProbeResult(
                id=probe_id,
                subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
                status=STATUS_FAIL,
                duration_ms=elapsed_ms,
                summary=f"Isolated probe timed out after {timeout_sec:.1f}s",
                detail=f"subprocess exceeded timeout={timeout_sec:.1f}s",
                remediation_id="probe_timeout",
                remediation_en="Probe hung past timeout (driver deadlock or blocked syscall); check GPU driver or restart the instance.",
                remediation_zh="隔离探针执行超时（可能由驱动卡死或阻塞系统调用导致），请检查 GPU 驱动或重启实例。",
                metrics={"timeout_sec": timeout_sec},
            )
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return _sanitize_result(
            ProbeResult(
                id=probe_id,
                subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
                status=STATUS_FAIL,
                duration_ms=elapsed_ms,
                summary=f"Failed to spawn isolated probe child: {exc}",
                detail=str(exc),
                remediation_id="probe_spawn_failed",
                remediation_en="Could not launch Python subprocess for isolated probe.",
                remediation_zh="无法拉起隔离探针 Python 子进程。",
            )
        )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    stderr_tail = redact_text((proc.stderr or "").strip(), single_line=True)[-256:]

    if proc.returncode < 0:
        return _signal_failure_result(probe_id, -proc.returncode, elapsed_ms, stderr_tail)

    if proc.returncode != 0:
        return _sanitize_result(
            ProbeResult(
                id=probe_id,
                subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
                status=STATUS_FAIL,
                duration_ms=elapsed_ms,
                summary=f"Isolated probe exited with code {proc.returncode}",
                detail=stderr_tail or f"exit_code={proc.returncode}",
                remediation_id="probe_child_error",
                remediation_en="Isolated probe child exited abnormally; see detail/stderr for cause.",
                remediation_zh="隔离探针子进程非零退出，请查看详情中的 stderr 线索。",
                metrics={"exit_code": proc.returncode},
            )
        )

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict) and parsed.get("id") == probe_id:
                    return _sanitize_result(ProbeResult.from_dict(parsed))
            except ValueError:
                continue

    return _sanitize_result(
        ProbeResult(
            id=probe_id,
            subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
            status=STATUS_FAIL,
            duration_ms=elapsed_ms,
            summary="Isolated probe produced invalid JSON output",
            detail=stderr_tail or redact_text((proc.stdout or "").strip(), single_line=True)[-256:],
            remediation_id="probe_bad_output",
            remediation_en="Child probe did not output valid JSON; check LD_PRELOAD or Python environment.",
            remediation_zh="隔离探针子进程未输出合法 JSON，请检查 LD_PRELOAD 或 Python 运行环境。",
        )
    )


def _run_inproc_probe(probe_id: str, *, runtime_dir: str | None) -> ProbeResult:
    if runtime_dir is not None and probe_id in _RUNTIME_DIR_INPROC_PROBES:
        t0 = time.monotonic()
        try:
            fn: Any = PROBE_REGISTRY[probe_id]
            return _sanitize_result(fn(runtime_dir=runtime_dir))
        except Exception as exc:
            return _sanitize_result(
                ProbeResult(
                    id=probe_id,
                    subsystem=PROBE_SUBSYSTEM.get(probe_id, "env"),
                    status=STATUS_FAIL,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    summary=f"Probe raised {type(exc).__name__}: {exc}",
                    detail=f"{type(exc).__name__}: {exc}",
                    remediation_id="probe_exception",
                    remediation_en="Unexpected error inside probe.",
                    remediation_zh="探针执行出现未预期异常。",
                )
            )
    return ProbeResult.from_dict(run_probe_child(probe_id))


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def read_host_facts(runtime_dir: str | None = None) -> dict[str, Any] | None:
    """Safely read Phase D2 /run/user/0/oronix-host-facts.json (O_NOFOLLOW + S_ISREG + <=16 KiB + schemaVersion==1)."""
    rt_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")
    path = os.path.join(rt_dir, "oronix-host-facts.json")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size <= 0 or st.st_size > MAX_HOST_FACTS_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_HOST_FACTS_BYTES:
            part = os.read(fd, min(4096, MAX_HOST_FACTS_BYTES + 1 - total))
            if not part:
                break
            chunks.append(part)
            total += len(part)
        if total == 0 or total > MAX_HOST_FACTS_BYTES:
            return None
        parsed = json.loads(b"".join(chunks).decode("utf-8"), parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if not isinstance(parsed, dict):
        return None
    ver = parsed.get("schemaVersion")
    if type(ver) is not int or ver != 1:
        return None

    filtered: dict[str, Any] = {}
    for key in HOST_FACTS_ALLOWED_KEYS:
        if key in parsed:
            val = parsed[key]
            if isinstance(val, (bool, int, float)) or val is None:
                filtered[key] = val
            elif isinstance(val, str):
                filtered[key] = redact_text(val, single_line=True)[:256]
    return filtered


def _read_nofile_limits() -> tuple[int | None, int | None]:
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return (None if soft < 0 else int(soft), None if hard < 0 else int(hard))
    except (OSError, ValueError, AttributeError):
        return (None, None)


def _collect_environment(runtime_dir: str | None) -> dict[str, Any]:
    rt_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")
    rt_ok = False
    try:
        st = os.stat(rt_dir)
        rt_ok = stat.S_ISDIR(st.st_mode) and os.access(rt_dir, os.R_OK | os.W_OK)
    except OSError:
        rt_ok = False

    nofile_soft, nofile_hard = _read_nofile_limits()

    return {
        "arch": platform.machine(),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "rlimit_nofile_soft": nofile_soft,
        "rlimit_nofile_hard": nofile_hard,
        "wayland_display": redact_text(os.environ.get("WAYLAND_DISPLAY", ""), single_line=True),
        "x11_display": redact_text(os.environ.get("DISPLAY", ""), single_line=True),
        "vk_driver_files": redact_text(
            os.environ.get("VK_DRIVER_FILES") or os.environ.get("VK_ICD_FILENAMES") or "",
            single_line=True,
        ),
        "panvk_kbase_dri3": redact_text(os.environ.get("PANVK_KBASE_DRI3", ""), single_line=True),
        "zink_enabled": (
            os.environ.get("MESA_LOADER_DRIVER_OVERRIDE") == "zink"
            or os.environ.get("GALLIUM_DRIVER") == "zink"
        ),
        "is_fake_root": os.geteuid() == 0,
        "xdg_runtime_dir_ok": rt_ok,
    }


def run_probes(
    profile: str = "all",
    probe_ids: list[str] | None = None,
    timeout_sec: float = 4.0,
    python_exe: str | None = None,
    runtime_dir: str | None = None,
) -> DoctorReport:
    """Run selected probes strictly serially with subprocess isolation for hazardous probes."""
    if probe_ids is not None:
        selected: list[str] = []
        for pid in probe_ids:
            if pid not in PROBE_REGISTRY:
                raise ValueError(f"Unknown probe ID: {pid!r}")
            selected.append(pid)
        effective_profile = "custom" if selected else (profile if profile in PROFILES else "custom")
    else:
        if profile not in PROFILES:
            raise ValueError(f"Unknown profile: {profile!r}")
        selected = list(PROFILES[profile])
        effective_profile = profile

    timeout = max(0.2, float(timeout_sec))
    results: list[ProbeResult] = []
    for pid in selected:
        if pid in ISOLATED_PROBE_IDS:
            results.append(
                _run_isolated_probe(
                    pid,
                    timeout_sec=timeout,
                    python_exe=python_exe,
                    runtime_dir=runtime_dir,
                )
            )
        else:
            results.append(_run_inproc_probe(pid, runtime_dir=runtime_dir))

    counts: dict[str, int] = {status: 0 for status in VALID_STATUSES}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1

    if counts[STATUS_FAIL] > 0:
        overall = STATUS_FAIL
    elif counts[STATUS_WARN] > 0:
        overall = STATUS_WARN
    else:
        overall = STATUS_PASS

    env = _collect_environment(runtime_dir)
    host_facts = read_host_facts(runtime_dir=runtime_dir)
    generated_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    code = compute_fingerprint(
        results,
        profile=effective_profile,
        arch=env["arch"],
        schema_version=SCHEMA_VERSION,
    )

    return DoctorReport(
        schema_version=SCHEMA_VERSION,
        doctor_version=DOCTOR_VERSION,
        generated_at_utc=generated_at_utc,
        profile=effective_profile,
        code=code,
        overall=overall,
        counts=counts,
        environment=env,
        host_facts=host_facts,
        results=results,
    )


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "\n... [truncated]\n") -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    clipped = raw[:budget].decode("utf-8", errors="ignore")
    return clipped + suffix


def format_text_report(report: DoctorReport, lang: str = "zh-CN") -> str:
    """Format a redacted, plain-text Doctor report capped at <= 8 KiB UTF-8."""
    is_zh = str(lang or "").lower().startswith("zh")
    lines: list[str] = [
        "=== Oronix Doctor Report ===",
        f"Code: {report.code} | Overall: {report.overall} | Profile: {report.profile} | Doctor: v{report.doctor_version}",
        f"Generated: {report.generated_at_utc}",
        "Counts: "
        + " ".join(f"{k}={int(report.counts.get(k, 0))}" for k in VALID_STATUSES),
        "",
        "[Environment]",
    ]
    env = report.environment or {}
    nofile_soft = env.get("rlimit_nofile_soft")
    nofile_hard = env.get("rlimit_nofile_hard")
    nofile_part = f" | NOFILE: {nofile_soft}/{nofile_hard}" if nofile_soft is not None else ""
    lines.append(
        f"Arch: {env.get('arch', '')} | Kernel: {env.get('kernel', '')} | Python: {env.get('python', '')}{nofile_part}"
    )
    lines.append(
        f"Display: wayland={env.get('wayland_display') or 'unset'} | x11={env.get('x11_display') or 'unset'}"
    )
    panvk_dri3_part = (
        f" | panvk_dri3={env.get('panvk_kbase_dri3')}"
        if env.get("panvk_kbase_dri3")
        else ""
    )
    lines.append(
        f"GPU: zink={'on' if env.get('zink_enabled') else 'off'} | "
        f"vk_icd={env.get('vk_driver_files') or 'default'}{panvk_dri3_part} | "
        f"fake_root={'yes' if env.get('is_fake_root') else 'no'}"
    )

    if isinstance(report.host_facts, dict) and report.host_facts:
        hf = report.host_facts
        lines.append("")
        lines.append("[Host Facts]")
        parts = []
        for k in ("appVersion", "sdkInt", "socModel", "gpuRenderer", "waylandGpuLabel", "hostGpuMode"):
            if k in hf and hf[k] not in (None, ""):
                parts.append(f"{k}={hf[k]}")
        if parts:
            lines.append(" | ".join(parts))

    lines.append("")
    lines.append("[Probes]")
    for item in report.results:
        lines.append(f"[{item.status}] {item.id} ({item.duration_ms}ms): {item.summary}")
        if item.detail and item.status in (STATUS_FAIL, STATUS_WARN):
            lines.append(f"  detail: {item.detail[:240]}")
        rem = item.remediation_zh if is_zh else item.remediation_en
        if not rem:
            rem = item.remediation_en or item.remediation_zh
        if rem and item.status in (STATUS_FAIL, STATUS_WARN):
            label = "建议" if is_zh else "fix"
            lines.append(f"  {label}: {rem}")

    text = redact_text("\n".join(lines) + "\n")
    return _truncate_utf8(text, MAX_TEXT_REPORT_BYTES)


def build_guest_bridge_payload(report: DoctorReport) -> dict[str, Any]:
    """Build <= 12 KiB schema v1 payload for Phase D2 Host readback (/run/user/0/oronix-doctor.json)."""
    def _make(max_summary: int) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "doctorVersion": str(report.doctor_version),
            "generatedAtUtc": str(report.generated_at_utc),
            "code": str(report.code),
            "overall": str(report.overall),
            "counts": {k: int(report.counts.get(k, 0)) for k in VALID_STATUSES},
            "items": [
                {
                    "id": str(item.id)[:64],
                    "status": str(item.status),
                    "summary": redact_text(item.summary, single_line=True)[:max_summary],
                }
                for item in report.results[:32]
            ],
        }

    for cap in (160, 100, 64, 32):
        payload = _make(cap)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) <= MAX_BRIDGE_JSON_BYTES:
            return payload

    payload = _make(16)
    payload["items"] = payload["items"][:16]
    return payload


def _atomic_write_nofollow(target_path: str, content: bytes, mode: int = 0o600) -> str | None:
    parent = os.path.dirname(os.path.abspath(target_path))
    if not os.path.isdir(parent):
        return None
    tmp_name = f".{os.path.basename(target_path)}.{secrets.token_hex(8)}.tmp"
    tmp_path = os.path.join(parent, tmp_name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = -1
    created = False
    try:
        fd = os.open(tmp_path, flags, mode)
        created = True
        view = memoryview(content)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target_path)
        created = False
        return target_path
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def write_doctor_artifacts(
    report: DoctorReport,
    lang: str = "zh-CN",
    home_dir: str | None = None,
    runtime_dir: str | None = None,
) -> dict[str, str | None]:
    """Atomically write ~/oronix-doctor-latest.txt (<=8 KiB) and $XDG_RUNTIME_DIR/oronix-doctor.json (<=12 KiB)."""
    h_dir = home_dir if home_dir is not None else os.path.expanduser("~")
    r_dir = runtime_dir if runtime_dir is not None else (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/0")

    txt_bytes = format_text_report(report, lang=lang).encode("utf-8")[:MAX_TEXT_REPORT_BYTES]
    bridge_json = json.dumps(
        build_guest_bridge_payload(report),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    text_path = _atomic_write_nofollow(os.path.join(h_dir, "oronix-doctor-latest.txt"), txt_bytes, 0o600)
    json_path = _atomic_write_nofollow(os.path.join(r_dir, "oronix-doctor.json"), bridge_json, 0o600)
    return {"text_path": text_path, "json_path": json_path}


def _generate_wav_beep(duration_sec: float = 0.3, freq_hz: float = 440.0, rate: int = 48000) -> bytes:
    nframes = max(1, int(rate * duration_sec))
    fade = min(480, nframes // 6)
    pcm = bytearray(nframes * 2)
    for i in range(nframes):
        env = 1.0
        if fade > 0:
            if i < fade:
                env = i / fade
            elif i > nframes - fade:
                env = (nframes - i) / fade
        sample = int(math.sin(2.0 * math.pi * freq_hz * i / rate) * 7000.0 * env)
        struct.pack_into("<h", pcm, i * 2, sample)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


def _lab_result(
    lab_id: str,
    *,
    ok: bool,
    status: str,
    exit_code: int | None,
    t0: float,
    output: str,
    summary_en: str,
    summary_zh: str,
) -> dict[str, Any]:
    return {
        "ok": bool(ok),
        "lab_id": lab_id,
        "status": status,
        "exit_code": exit_code,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "output": redact_text(output)[:MAX_LAB_OUTPUT_CHARS],
        "summary_en": redact_text(summary_en, single_line=True),
        "summary_zh": redact_text(summary_zh, single_line=True),
    }


def run_lab_test(lab_id: str, timeout_sec: float | None = None) -> dict[str, Any]:
    """Execute one interactive lab test from the closed LAB_TESTS allowlist."""
    if lab_id not in LAB_TESTS:
        raise ValueError(f"Unsupported lab test: {lab_id!r}")

    t0 = time.monotonic()
    default_t = float(LAB_TESTS[lab_id]["timeout_sec"])
    timeout = max(0.5, min(60.0, float(timeout_sec) if timeout_sec is not None else default_t))

    if lab_id == "vkcube":
        exe = shutil.which("vkcube-wayland") or shutil.which("vkcube")
        if not exe:
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_SKIP,
                exit_code=None,
                t0=t0,
                output="",
                summary_en="vkcube is not installed (install preset-gpu-benchmark or vulkan-tools).",
                summary_zh="未安装 vkcube（可在软件商店安装 GPU 基准预设或 vulkan-tools）。",
            )
        # Unified vulkan-tools ships only `vkcube`; pass `--wsi wayland` so Xwayland DISPLAY never hijacks WSI.
        cmd = [exe, "--wsi", "wayland"] if os.path.basename(exe) == "vkcube" else [exe]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            if proc.returncode == 0:
                return _lab_result(
                    lab_id,
                    ok=True,
                    status=STATUS_PASS,
                    exit_code=0,
                    t0=t0,
                    output=out,
                    summary_en="vkcube ran and exited cleanly.",
                    summary_zh="vkcube 运行并正常退出。",
                )
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_FAIL,
                exit_code=proc.returncode,
                t0=t0,
                output=out,
                summary_en=f"vkcube failed with exit code {proc.returncode}.",
                summary_zh=f"vkcube 异常退出（返回码 {proc.returncode}）。",
            )
        except subprocess.TimeoutExpired as exc:
            # vkcube runs continuously until closed; surviving the full window confirms live rendering.
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            out = "\n".join(part for part in (stdout, stderr) if part)
            return _lab_result(
                lab_id,
                ok=True,
                status=STATUS_PASS,
                exit_code=None,
                t0=t0,
                output=out,
                summary_en=f"vkcube rendered continuously for {timeout:.0f}s without crashing.",
                summary_zh=f"vkcube 连续渲染 {timeout:.0f} 秒未崩溃。",
            )
        except OSError as exc:
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_FAIL,
                exit_code=None,
                t0=t0,
                output=str(exc),
                summary_en=f"Failed to launch vkcube: {exc}",
                summary_zh=f"启动 vkcube 失败：{exc}",
            )

    if lab_id == "glmark2":
        exe = shutil.which("glmark2-wayland") or shutil.which("glmark2")
        if not exe:
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_SKIP,
                exit_code=None,
                t0=t0,
                output="",
                summary_en="glmark2-wayland is not installed (install preset-gpu-benchmark or glmark2).",
                summary_zh="未安装 glmark2-wayland（可在软件商店安装 GPU 基准预设或 glmark2）。",
            )
        cmd = [exe, "--size", "1280x720", "-b", "build:duration=3.0"]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            if proc.returncode == 0:
                return _lab_result(
                    lab_id,
                    ok=True,
                    status=STATUS_PASS,
                    exit_code=0,
                    t0=t0,
                    output=out,
                    summary_en="glmark2 short benchmark completed.",
                    summary_zh="glmark2 短基准测试完成。",
                )
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_FAIL,
                exit_code=proc.returncode,
                t0=t0,
                output=out,
                summary_en=f"glmark2 failed with exit code {proc.returncode}.",
                summary_zh=f"glmark2 运行失败（返回码 {proc.returncode}）。",
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            has_fps = "fps:" in out.lower() or "score:" in out.lower()
            return _lab_result(
                lab_id,
                ok=has_fps,
                status=STATUS_PASS if has_fps else STATUS_WARN,
                exit_code=None,
                t0=t0,
                output=out,
                summary_en="glmark2 hit time limit" + (" (FPS recorded)." if has_fps else " without FPS output."),
                summary_zh="glmark2 达到时长上限" + ("（已输出帧率）。" if has_fps else "（未输出帧率）。"),
            )
        except OSError as exc:
            return _lab_result(
                lab_id,
                ok=False,
                status=STATUS_FAIL,
                exit_code=None,
                t0=t0,
                output=str(exc),
                summary_en=f"Failed to launch glmark2: {exc}",
                summary_zh=f"启动 glmark2 失败：{exc}",
            )

    if lab_id == "audio_beep":
        paplay = shutil.which("paplay")
        if paplay:
            wav_bytes = _generate_wav_beep()
            try:
                proc = subprocess.run(
                    [paplay, "--file-format=wav", "-"],
                    input=wav_bytes,
                    capture_output=True,
                    timeout=timeout,
                )
                out = (proc.stdout or b"").decode("utf-8", errors="replace") + (proc.stderr or b"").decode("utf-8", errors="replace")
                if proc.returncode == 0:
                    return _lab_result(
                        lab_id,
                        ok=True,
                        status=STATUS_PASS,
                        exit_code=0,
                        t0=t0,
                        output=out,
                        summary_en="Played 0.3s 440Hz test tone via paplay.",
                        summary_zh="已通过 paplay 播放 0.3 秒 440Hz 测试音。",
                    )
                return _lab_result(
                    lab_id,
                    ok=False,
                    status=STATUS_FAIL,
                    exit_code=proc.returncode,
                    t0=t0,
                    output=out,
                    summary_en=f"paplay failed with exit code {proc.returncode}.",
                    summary_zh=f"paplay 试音失败（返回码 {proc.returncode}）。",
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return _lab_result(
                    lab_id,
                    ok=False,
                    status=STATUS_FAIL,
                    exit_code=None,
                    t0=t0,
                    output=str(exc),
                    summary_en=f"paplay timed out or errored: {exc}",
                    summary_zh=f"paplay 试音超时或出错：{exc}",
                )

        if os.environ.get("PULSE_SERVER"):
            try:
                ok, msg = pa_play_beep_tcp(timeout_sec=timeout)
                return _lab_result(
                    lab_id,
                    ok=ok,
                    status=STATUS_PASS if ok else STATUS_FAIL,
                    exit_code=0 if ok else 1,
                    t0=t0,
                    output=msg,
                    summary_en=msg,
                    summary_zh="已通过 PulseAudio TCP v21 播放 0.3 秒 440Hz 试音。" if ok else f"PulseAudio TCP 试音失败：{msg}",
                )
            except Exception as exc:
                return _lab_result(
                    lab_id,
                    ok=False,
                    status=STATUS_FAIL,
                    exit_code=1,
                    t0=t0,
                    output=str(exc),
                    summary_en=f"PulseAudio TCP beep failed: {exc}",
                    summary_zh=f"PulseAudio TCP 试音失败：{exc}",
                )

        return _lab_result(
            lab_id,
            ok=False,
            status=STATUS_SKIP,
            exit_code=None,
            t0=t0,
            output="",
            summary_en="Neither paplay nor PULSE_SERVER is available for audio test.",
            summary_zh="未安装 paplay 且未配置 PULSE_SERVER，无法执行试音。",
        )

    # lab_id == "zenity_ime"
    zenity = shutil.which("zenity")
    kdialog = shutil.which("kdialog")
    if zenity:
        cmd = [
            zenity,
            "--entry",
            "--title=Oronix Doctor IME Test",
            "--text=请尝试输入中文或英文 / Type Chinese or English text:",
        ]
        tool_name = "zenity"
    elif kdialog:
        cmd = [
            kdialog,
            "--title",
            "Oronix Doctor IME Test",
            "--inputbox",
            "请尝试输入中文或英文 / Type Chinese or English text:",
        ]
        tool_name = "kdialog"
    else:
        return _lab_result(
            lab_id,
            ok=False,
            status=STATUS_SKIP,
            exit_code=None,
            t0=t0,
            output="",
            summary_en="Neither zenity nor kdialog is installed.",
            summary_zh="未安装 zenity 或 kdialog，请先安装后再测试原生对话框与中文输入法。",
        )

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        entered = (proc.stdout or "").strip()
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in entered)
        if proc.returncode == 0:
            return _lab_result(
                lab_id,
                ok=True,
                status=STATUS_PASS,
                exit_code=0,
                t0=t0,
                output=f"tool={tool_name}, chars={len(entered)}, cjk={has_cjk}",
                summary_en=f"{tool_name} dialog succeeded (chars={len(entered)}, cjk={has_cjk}).",
                summary_zh=f"{tool_name} 对话框输入成功（长度 {len(entered)}，含中文={'是' if has_cjk else '否'}）。",
            )
        if proc.returncode == 1:
            return _lab_result(
                lab_id,
                ok=True,
                status=STATUS_INFO,
                exit_code=1,
                t0=t0,
                output=f"tool={tool_name}, cancelled",
                summary_en=f"{tool_name} dialog opened and was cancelled by user.",
                summary_zh=f"{tool_name} 对话框已正常弹出（用户取消输入）。",
            )
        return _lab_result(
            lab_id,
            ok=False,
            status=STATUS_FAIL,
            exit_code=proc.returncode,
            t0=t0,
            output=(proc.stderr or proc.stdout or "").strip(),
            summary_en=f"{tool_name} failed with exit code {proc.returncode}.",
            summary_zh=f"{tool_name} 启动失败（返回码 {proc.returncode}）。",
        )
    except subprocess.TimeoutExpired:
        return _lab_result(
            lab_id,
            ok=False,
            status=STATUS_WARN,
            exit_code=None,
            t0=t0,
            output="",
            summary_en=f"{tool_name} dialog timed out after {timeout:.0f}s.",
            summary_zh=f"{tool_name} 对话框等待输入超时（{timeout:.0f} 秒）。",
        )
    except OSError as exc:
        return _lab_result(
            lab_id,
            ok=False,
            status=STATUS_FAIL,
            exit_code=None,
            t0=t0,
            output=str(exc),
            summary_en=f"Failed to launch {tool_name}: {exc}",
            summary_zh=f"启动 {tool_name} 失败：{exc}",
        )


def _main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "--probe-child":
        result = run_probe_child(args[1])
        sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        return 0
    sys.stderr.write("Usage: python3 -m oronix_doctor.engine --probe-child <probe_id>\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())

__all__ = [
    "ALL_PROBE_IDS",
    "ISOLATED_PROBE_IDS",
    "LAB_TESTS",
    "PROFILES",
    "build_guest_bridge_payload",
    "format_text_report",
    "read_host_facts",
    "run_lab_test",
    "run_probe_child",
    "run_probes",
    "write_doctor_artifacts",
]
