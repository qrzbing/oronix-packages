"""Frozen data structures and constants for Oronix Doctor (CONTRACT_DOCTOR_D1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import DOCTOR_VERSION, SCHEMA_VERSION

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
STATUS_SKIP = "SKIP"
STATUS_INFO = "INFO"

VALID_STATUSES: tuple[str, ...] = (
    STATUS_PASS,
    STATUS_WARN,
    STATUS_FAIL,
    STATUS_SKIP,
    STATUS_INFO,
)

SUBSYSTEMS: tuple[str, ...] = (
    "janux",
    "gpu",
    "display",
    "io",
    "portal",
    "env",
)

ALL_PROBE_IDS: tuple[str, ...] = (
    "janux.memfd_dup_ro",
    "janux.robust_list",
    "janux.pci_proc_net",
    "janux.execmod",
    "janux.glibc_identity",
    "gpu.device_nodes",
    "gpu.icd_zink_shim",
    "gpu.vulkan_egl_probe",
    "wayland.globals_dmabuf",
    "xwayland.display",
    "audio.pulse_tcp",
    "input.vinput_devices",
    "portal.dbus_chooser",
    "env.fonts_nix_sandbox",
)

PROBE_SUBSYSTEM: dict[str, str] = {
    "janux.memfd_dup_ro": "janux",
    "janux.robust_list": "janux",
    "janux.pci_proc_net": "janux",
    "janux.execmod": "janux",
    "janux.glibc_identity": "janux",
    "gpu.device_nodes": "gpu",
    "gpu.icd_zink_shim": "gpu",
    "gpu.vulkan_egl_probe": "gpu",
    "wayland.globals_dmabuf": "display",
    "xwayland.display": "display",
    "audio.pulse_tcp": "io",
    "input.vinput_devices": "io",
    "portal.dbus_chooser": "portal",
    "env.fonts_nix_sandbox": "env",
}

ISOLATED_PROBE_IDS: frozenset[str] = frozenset(
    {
        "janux.memfd_dup_ro",
        "janux.robust_list",
        "janux.execmod",
        "gpu.icd_zink_shim",
        "gpu.vulkan_egl_probe",
    }
)

PROFILES: dict[str, tuple[str, ...]] = {
    "all": ALL_PROBE_IDS,
    "gpu": (
        "gpu.device_nodes",
        "gpu.icd_zink_shim",
        "gpu.vulkan_egl_probe",
        "wayland.globals_dmabuf",
    ),
    "janux": (
        "janux.memfd_dup_ro",
        "janux.robust_list",
        "janux.pci_proc_net",
        "janux.execmod",
        "janux.glibc_identity",
    ),
    "desktop": (
        "wayland.globals_dmabuf",
        "xwayland.display",
        "audio.pulse_tcp",
        "input.vinput_devices",
        "portal.dbus_chooser",
        "env.fonts_nix_sandbox",
    ),
    "net": (
        "janux.pci_proc_net",
        "env.fonts_nix_sandbox",
    ),
}

LAB_TESTS: dict[str, dict[str, Any]] = {
    "vkcube": {
        "id": "vkcube",
        "timeout_sec": 6.0,
        "title_en": "Wayland Vulkan Cube (vkcube)",
        "title_zh": "Wayland Vulkan 立方体 (vkcube)",
        "desc_en": "Runs vkcube (Wayland) for 6s to verify Wayland Vulkan presentation.",
        "desc_zh": "限时 6 秒运行 vkcube (Wayland) 验证 Wayland Vulkan 渲染窗口。",
    },
    "glmark2": {
        "id": "glmark2",
        "timeout_sec": 15.0,
        "title_en": "OpenGL / Zink Benchmark (glmark2)",
        "title_zh": "OpenGL / Zink 短基准 (glmark2)",
        "desc_en": "Runs a short glmark2-wayland pass (15s cap) to verify EGL/Zink.",
        "desc_zh": "限时 15 秒运行 glmark2-wayland 短基准验证 EGL/Zink。",
    },
    "audio_beep": {
        "id": "audio_beep",
        "timeout_sec": 5.0,
        "title_en": "PulseAudio Tone Test (440 Hz)",
        "title_zh": "PulseAudio 试音 (440 Hz)",
        "desc_en": "Plays a 0.3s 440 Hz tone via paplay or PulseAudio TCP v21.",
        "desc_zh": "通过 paplay 或纯 Python PulseAudio TCP v21 播放 0.3 秒 440 Hz 提示音。",
    },
    "zenity_ime": {
        "id": "zenity_ime",
        "timeout_sec": 30.0,
        "title_en": "Dialog & Chinese IME Test (zenity/kdialog)",
        "title_zh": "原生对话框与中文输入法测试 (zenity/kdialog)",
        "desc_en": "Opens a Wayland input dialog to test native popups and Chinese IME.",
        "desc_zh": "拉起 zenity/kdialog 验证原生 Wayland 对话框与中文输入法。",
    },
}

MAX_DETAIL_CHARS = 1024


@dataclass
class ProbeResult:
    id: str
    subsystem: str
    status: str
    duration_ms: int
    summary: str
    detail: str = ""
    remediation_id: str = "ok"
    remediation_en: str = ""
    remediation_zh: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "subsystem": str(self.subsystem),
            "status": str(self.status),
            "duration_ms": int(self.duration_ms),
            "summary": str(self.summary),
            "detail": str(self.detail)[:MAX_DETAIL_CHARS],
            "remediation_id": str(self.remediation_id),
            "remediation_en": str(self.remediation_en),
            "remediation_zh": str(self.remediation_zh),
            "metrics": dict(self.metrics) if isinstance(self.metrics, dict) else {},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProbeResult:
        status = str(data.get("status", STATUS_FAIL))
        if status not in VALID_STATUSES:
            status = STATUS_FAIL
        metrics = data.get("metrics")
        return cls(
            id=str(data.get("id", "")),
            subsystem=str(data.get("subsystem", "")),
            status=status,
            duration_ms=max(0, int(data.get("duration_ms", 0))),
            summary=str(data.get("summary", "")),
            detail=str(data.get("detail", ""))[:MAX_DETAIL_CHARS],
            remediation_id=str(data.get("remediation_id", "ok")),
            remediation_en=str(data.get("remediation_en", "")),
            remediation_zh=str(data.get("remediation_zh", "")),
            metrics=dict(metrics) if isinstance(metrics, dict) else {},
        )


@dataclass
class DoctorReport:
    schema_version: int
    doctor_version: str
    generated_at_utc: str
    profile: str
    code: str
    overall: str
    counts: dict[str, int]
    environment: dict[str, Any]
    host_facts: dict[str, Any] | None
    results: list[ProbeResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "doctor_version": str(self.doctor_version),
            "generated_at_utc": str(self.generated_at_utc),
            "profile": str(self.profile),
            "code": str(self.code),
            "overall": str(self.overall),
            "counts": {k: int(self.counts.get(k, 0)) for k in VALID_STATUSES},
            "environment": dict(self.environment),
            "host_facts": dict(self.host_facts) if isinstance(self.host_facts, dict) else None,
            "results": [r.to_dict() for r in self.results],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DoctorReport:
        raw_counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
        counts = {k: max(0, int(raw_counts.get(k, 0))) for k in VALID_STATUSES}
        raw_env = data.get("environment")
        raw_facts = data.get("host_facts")
        raw_results = data.get("results") if isinstance(data.get("results"), list) else []
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            doctor_version=str(data.get("doctor_version", DOCTOR_VERSION)),
            generated_at_utc=str(data.get("generated_at_utc", "")),
            profile=str(data.get("profile", "all")),
            code=str(data.get("code", "OX-000000")),
            overall=str(data.get("overall", STATUS_PASS)),
            counts=counts,
            environment=dict(raw_env) if isinstance(raw_env, dict) else {},
            host_facts=dict(raw_facts) if isinstance(raw_facts, dict) else None,
            results=[
                r if isinstance(r, ProbeResult) else ProbeResult.from_dict(r)
                for r in raw_results
                if isinstance(r, (ProbeResult, dict))
            ],
        )
