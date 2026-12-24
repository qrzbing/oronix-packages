"""Registry of the 14 frozen Oronix Doctor micro-probes."""

from __future__ import annotations

from collections.abc import Callable

from ..schema import ALL_PROBE_IDS, ProbeResult
from .display_probes import probe_wayland_globals_dmabuf, probe_xwayland_display
from .env_probes import probe_env_fonts_nix_sandbox
from .gpu_probes import probe_device_nodes, probe_icd_zink_shim, probe_vulkan_egl
from .io_probes import (
    probe_audio_pulse_tcp,
    probe_input_vinput_devices,
    probe_portal_dbus_chooser,
)
from .janux_probes import (
    probe_execmod,
    probe_glibc_identity,
    probe_memfd_dup_ro,
    probe_pci_proc_net,
    probe_robust_list,
)

PROBE_REGISTRY: dict[str, Callable[[], ProbeResult]] = {
    "janux.memfd_dup_ro": probe_memfd_dup_ro,
    "janux.robust_list": probe_robust_list,
    "janux.pci_proc_net": probe_pci_proc_net,
    "janux.execmod": probe_execmod,
    "janux.glibc_identity": probe_glibc_identity,
    "gpu.device_nodes": probe_device_nodes,
    "gpu.icd_zink_shim": probe_icd_zink_shim,
    "gpu.vulkan_egl_probe": probe_vulkan_egl,
    "wayland.globals_dmabuf": probe_wayland_globals_dmabuf,
    "xwayland.display": probe_xwayland_display,
    "audio.pulse_tcp": probe_audio_pulse_tcp,
    "input.vinput_devices": probe_input_vinput_devices,
    "portal.dbus_chooser": probe_portal_dbus_chooser,
    "env.fonts_nix_sandbox": probe_env_fonts_nix_sandbox,
}


def get_probe(probe_id: str) -> Callable[[], ProbeResult]:
    """Return the probe callable for a frozen probe ID, or raise KeyError."""
    return PROBE_REGISTRY[probe_id]


__all__ = ["ALL_PROBE_IDS", "PROBE_REGISTRY", "get_probe"]
