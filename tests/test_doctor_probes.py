"""Comprehensive unit tests for Oronix Doctor Phase D1A probes, engine, redaction, and security."""

from __future__ import annotations

import http.server
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_DOCTOR_SRC = Path(__file__).resolve().parent.parent / "pkgs" / "doctor" / "src"
if str(_DOCTOR_SRC) not in sys.path:
    sys.path.insert(0, str(_DOCTOR_SRC))

from oronix_doctor import DOCTOR_VERSION, SCHEMA_VERSION
from oronix_doctor.engine import (
    ALL_PROBE_IDS,
    ISOLATED_PROBE_IDS,
    LAB_TESTS,
    PROFILES,
    build_guest_bridge_payload,
    format_text_report,
    read_host_facts,
    run_lab_test,
    run_probe_child,
    run_probes,
    write_doctor_artifacts,
)
from oronix_doctor.fingerprint import compute_fingerprint
from oronix_doctor.probes import PROBE_REGISTRY
from oronix_doctor.probes.display_probes import (
    DRM_FORMAT_MOD_LINEAR,
    WLGPU_MOD_QCOM_COMPRESSED,
    _wl_pack_msg,
    _wl_pack_str,
    _wl_unpack_str,
    probe_wayland_globals_dmabuf,
    probe_xwayland_display,
)
from oronix_doctor.probes.env_probes import parse_nix_substituters, probe_env_fonts_nix_sandbox
from oronix_doctor.probes.gpu_probes import (
    _inspect_panvk_binary,
    _probe_egl_via_ctypes,
    _probe_vulkan_via_ctypes,
    probe_device_nodes,
    probe_icd_zink_shim,
    probe_vulkan_egl,
)
from oronix_doctor.probes.io_probes import (
    PA_CHAN_CTRL,
    PA_CMD_AUTH,
    PA_CMD_CREATE_PLAYBACK_STREAM,
    PA_CMD_DELETE_PLAYBACK_STREAM,
    PA_CMD_DRAIN_PLAYBACK_STREAM,
    PA_CMD_ERROR,
    PA_CMD_GET_SERVER_INFO,
    PA_CMD_REPLY,
    PA_COOKIE_LEN,
    PA_DESC_BYTES,
    PA_FMT_S16LE,
    PA_PROTO_VER,
    _dbus_align,
    _dbus_write_sig,
    _dbus_write_str,
    _pa_frame,
    _pa_u32,
    pa_play_beep_tcp,
    parse_dbus_unix_address,
    parse_pulse_server,
    probe_audio_pulse_tcp,
    probe_input_vinput_devices,
    probe_portal_dbus_chooser,
)
from oronix_doctor.probes.janux_probes import (
    probe_execmod,
    probe_glibc_identity,
    probe_memfd_dup_ro,
    probe_pci_proc_net,
)
from oronix_doctor.redact import redact_text, strip_control_chars
from oronix_doctor.schema import (
    STATUS_FAIL,
    STATUS_INFO,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    DoctorReport,
    ProbeResult,
)


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _format_sysfs_bits(bits: list[int], word_bits: int | None = None) -> str:
    import ctypes

    bw = word_bits or (ctypes.sizeof(ctypes.c_ulong) * 8)
    if not bits:
        return "0"
    max_word = max(b // bw for b in bits)
    words = [0] * (max_word + 1)
    for b in bits:
        words[b // bw] |= 1 << (b % bw)
    return " ".join(f"{w:x}" for w in reversed(words))


class TestSchemaRedactFingerprint(unittest.TestCase):
    def test_contract_constants(self) -> None:
        self.assertEqual(DOCTOR_VERSION, "1.0.0")
        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertEqual(len(ALL_PROBE_IDS), 14)
        self.assertEqual(set(PROBE_REGISTRY.keys()), set(ALL_PROBE_IDS))
        self.assertEqual(
            ISOLATED_PROBE_IDS,
            frozenset(
                {
                    "janux.memfd_dup_ro",
                    "janux.robust_list",
                    "janux.execmod",
                    "gpu.icd_zink_shim",
                    "gpu.vulkan_egl_probe",
                }
            ),
        )
        self.assertEqual(set(PROFILES.keys()), {"all", "gpu", "janux", "desktop", "net"})
        self.assertEqual(set(LAB_TESTS.keys()), {"vkcube", "glmark2", "audio_beep", "zenity_ime"})

    def test_probe_result_and_report_roundtrip(self) -> None:
        long_detail = "A" * 2000
        pr = ProbeResult(
            id="janux.execmod",
            subsystem="janux",
            status=STATUS_PASS,
            duration_ms=12,
            summary="ok",
            detail=long_detail,
            metrics={"page_size": 4096},
        )
        d = pr.to_dict()
        self.assertEqual(len(d["detail"]), 1024)
        pr2 = ProbeResult.from_dict(d)
        self.assertEqual(pr2.id, "janux.execmod")
        self.assertEqual(pr2.metrics["page_size"], 4096)

        rep = DoctorReport(
            schema_version=1,
            doctor_version="1.0.0",
            generated_at_utc="2026-12-24T00:00:00Z",
            profile="janux",
            code="OX-123ABC",
            overall=STATUS_PASS,
            counts={STATUS_PASS: 1, STATUS_WARN: 0, STATUS_FAIL: 0, STATUS_SKIP: 0, STATUS_INFO: 0},
            environment={"arch": "x86_64"},
            host_facts={"schemaVersion": 1, "socModel": "SM8475"},
            results=[pr2],
        )
        rep2 = DoctorReport.from_dict(rep.to_dict())
        self.assertEqual(rep2.code, "OX-123ABC")
        self.assertEqual(rep2.host_facts["socModel"], "SM8475")
        self.assertEqual(len(rep2.results), 1)

    def test_redaction_strips_secrets_and_preserves_diagnostics(self) -> None:
        raw = (
            "\x1b[31mERROR\x1b[0m \x1b]0;title\x07 "
            "https://alice:hunter2@proxy.corp:8080/cache "
            "Authorization: Bearer abcdef1234567890 "
            "Basic dXNlcjpwYXNzMTIzNA== "
            "http_proxy=http://10.0.0.1:7890 "
            "token=mySecretToken99 password: 'p@ss' secret=topsecret "
            "pulse_cookie=deadbeef0123456789abcdef01234567 "
            "Cookie: sid=xyz123\n"
            "user=/home/alice/notes.txt "
            "ext=/storage/emulated/0/Download/private.pdf "
            "sd=/storage/1A2B-3C4D/DCIM/1.jpg "
            "sc=/sdcard/Secrets/a.txt "
            "dm=/data/media/0/Private/b.txt\n"
            "keep=/nix/store/abcd-mesa/lib /etc/os-release /proc/net/tcp today.honkai.oronix\x00\x07"
        )
        clean = redact_text(raw)
        self.assertNotIn("alice", clean)
        self.assertNotIn("hunter2", clean)
        self.assertNotIn("abcdef1234567890", clean)
        self.assertNotIn("dXNlcjpwYXNzMTIzNA==", clean)
        self.assertNotIn("10.0.0.1:7890", clean)
        self.assertNotIn("mySecretToken99", clean)
        self.assertNotIn("p@ss", clean)
        self.assertNotIn("topsecret", clean)
        self.assertNotIn("deadbeef0123456789", clean)
        self.assertNotIn("sid=xyz123", clean)
        self.assertNotIn("private.pdf", clean)
        self.assertNotIn("DCIM/1.jpg", clean)
        self.assertNotIn("Secrets/a.txt", clean)
        self.assertNotIn("Private/b.txt", clean)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\x00", clean)
        self.assertNotIn("\x07", clean)

        # Preserve technical diagnostics paths and identifiers.
        self.assertIn("/nix/store/abcd-mesa/lib", clean)
        self.assertIn("/etc/os-release", clean)
        self.assertIn("/proc/net/tcp", clean)
        self.assertIn("today.honkai.oronix", clean)
        self.assertIn("https://<redacted>@proxy.corp:8080/cache", clean)
        self.assertIn("/home/<redacted>/notes.txt", clean)
        self.assertIn("/storage/emulated/0/<redacted>", clean)
        self.assertEqual(strip_control_chars("a\x1b[32mb\r\nc\x00d", single_line=True), "ab cd")

    def test_fingerprint_deterministic(self) -> None:
        r1 = [
            ProbeResult("janux.execmod", "janux", STATUS_PASS, 5, "ok", remediation_id="ok"),
            ProbeResult("gpu.device_nodes", "gpu", STATUS_INFO, 2, "sw", remediation_id="gpu_software_only"),
        ]
        r2 = [
            ProbeResult("gpu.device_nodes", "gpu", STATUS_INFO, 999, "different summary", remediation_id="gpu_software_only"),
            ProbeResult("janux.execmod", "janux", STATUS_PASS, 123, "ok2", remediation_id="ok"),
        ]
        c1 = compute_fingerprint(r1, profile="all", arch="aarch64")
        c2 = compute_fingerprint(r2, profile="all", arch="aarch64")
        self.assertRegex(c1, r"^OX-[0-9A-F]{6}$")
        self.assertEqual(c1, c2)

        r3 = [
            ProbeResult("janux.execmod", "janux", STATUS_FAIL, 5, "fail", remediation_id="janux_execmod_denied"),
            r1[1],
        ]
        self.assertNotEqual(c1, compute_fingerprint(r3, profile="all", arch="aarch64"))


class TestJanuxProbes(unittest.TestCase):
    def test_memfd_dup_ro_real_linux(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOZ_SHM_NO_SEALS", None)
            res = probe_memfd_dup_ro()
        self.assertEqual(res.status, STATUS_PASS, res.detail)
        self.assertEqual(res.metrics.get("mprotect_rw_errno"), "EACCES")
        self.assertIn(res.metrics.get("mmap_rw_errno"), ("EPERM", "EACCES"))
        # Desktop Linux allows negative control without causing false FAIL/WARN.
        self.assertIn(res.metrics.get("neg_prefix_status"), ("INFO", "ENFORCED"))

    def test_memfd_moz_shm_no_seals_warns(self) -> None:
        with mock.patch.dict(os.environ, {"MOZ_SHM_NO_SEALS": "1"}):
            res = probe_memfd_dup_ro()
        self.assertEqual(res.status, STATUS_WARN)
        self.assertEqual(res.remediation_id, "moz_shm_no_seals_conflict")

    def test_robust_list_isolated_child_passes(self) -> None:
        rep = run_probes(probe_ids=["janux.robust_list"])
        self.assertEqual(len(rep.results), 1)
        self.assertEqual(rep.results[0].status, STATUS_PASS, rep.results[0].detail)
        self.assertTrue(rep.results[0].metrics.get("roundtrip_ok"))

    def test_execmod_real_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res = probe_execmod(temp_dir=td)
            self.assertEqual(res.status, STATUS_PASS, res.detail)
            self.assertTrue(res.metrics.get("cow_dirty"))
            self.assertEqual(os.listdir(td), [])

        # Verify mmap uses PROT_READ|PROT_WRITE and dirties byte 0 to 0x55 before mprotect(RX).
        import ctypes
        from oronix_doctor.probes import janux_probes as jp

        page_sz = jp._page_size()
        backing = ctypes.create_string_buffer(page_sz)
        observed: dict[str, object] = {}

        def fake_mmap(addr: object, length: int, prot: int, flags: int, fd: int, off: int) -> int:
            observed["mmap_prot"] = prot
            observed["mmap_flags"] = flags
            return ctypes.addressof(backing)

        def fake_mprotect(addr: int, length: int, prot: int) -> int:
            observed["dirty_byte_at_mprotect"] = ctypes.c_uint8.from_address(addr).value
            observed["mprotect_prot"] = prot
            return 0

        def fake_munmap(addr: int, length: int) -> int:
            return 0

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(jp, "_libc_memory_funcs", return_value=(fake_mmap, fake_mprotect, fake_munmap)):
                res = probe_execmod(temp_dir=td)
            self.assertEqual(res.status, STATUS_PASS, res.detail)
            self.assertEqual(observed["mmap_prot"], jp.PROT_READ | jp.PROT_WRITE)
            self.assertEqual(observed["mmap_flags"], jp.MAP_PRIVATE)
            self.assertEqual(observed["dirty_byte_at_mprotect"], 0x55)
            self.assertEqual(observed["mprotect_prot"], jp.PROT_READ | jp.PROT_EXEC)

    def test_pci_proc_net_real_and_failure(self) -> None:
        res = probe_pci_proc_net()
        self.assertIn(res.status, (STATUS_PASS, STATUS_WARN), res.detail)
        self.assertEqual(res.metrics.get("proc_net_tcp_status"), "ok")

        res_bad = probe_pci_proc_net(proc_pci_file="/nonexistent/pci/devices", proc_net_tcp_file="/nonexistent/net/tcp")
        self.assertEqual(res_bad.status, STATUS_FAIL)
        self.assertEqual(res_bad.remediation_id, "janux_procfs_denied")

    def test_glibc_identity_real_and_alpine_negative(self) -> None:
        res = probe_glibc_identity()
        if os.path.isfile("/etc/os-release"):
            self.assertEqual(res.status, STATUS_PASS, res.detail)
        else:
            self.assertEqual(res.status, STATUS_WARN, res.detail)
            self.assertEqual(res.remediation_id, "os_release_missing")

        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "etc"), exist_ok=True)
            os.makedirs(os.path.join(root, "lib"), exist_ok=True)
            with open(os.path.join(root, "etc", "os-release"), "w", encoding="utf-8") as fh:
                fh.write('ID=nixos\nPRETTY_NAME="Oronix Nix"\n')
            open(os.path.join(root, "lib", "ld-linux-aarch64.so.1"), "wb").close()
            ok = probe_glibc_identity(root_prefix=root)
            self.assertEqual(ok.status, STATUS_PASS)

            with open(os.path.join(root, "etc", "alpine-release"), "w", encoding="utf-8") as fh:
                fh.write("3.20.0\n")
            bad = probe_glibc_identity(root_prefix=root)
            self.assertEqual(bad.status, STATUS_FAIL)
            self.assertEqual(bad.remediation_id, "musl_rootfs_residue")

        # Oronix instance missing /root/.local/state/oronix/runtime -> runtime_base_missing
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "etc"), exist_ok=True)
            os.makedirs(os.path.join(root, "usr", "bin"), exist_ok=True)
            os.makedirs(os.path.join(root, "root", ".local", "state", "oronix"), exist_ok=True)
            with open(os.path.join(root, "etc", "os-release"), "w", encoding="utf-8") as fh:
                fh.write('ID=oronix\nPRETTY_NAME="Oronix Linux"\n')
            with open(os.path.join(root, "usr", "bin", "ldd"), "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexec /lib/ld-musl-aarch64.so.1 --list \"$@\"\n")
            res_missing = probe_glibc_identity(root_prefix=root)
            self.assertEqual(res_missing.status, STATUS_FAIL)
            self.assertEqual(res_missing.remediation_id, "runtime_base_missing")
            self.assertTrue(res_missing.metrics.get("oronix_runtime_missing"))

            # Portal ENOENT with missing runtime also reports runtime_base_missing
            portal_missing = probe_portal_dbus_chooser(
                dbus_address=f"unix:path={os.path.join(root, 'missing-bus')}",
                runtime_dir=root,
                root_prefix=root,
            )
            self.assertEqual(portal_missing.status, STATUS_FAIL)
            self.assertEqual(portal_missing.remediation_id, "runtime_base_missing")

            # Once runtime directory exists, missing bus reverts to portal_dbus_down
            os.makedirs(os.path.join(root, "root", ".local", "state", "oronix", "runtime"), exist_ok=True)
            portal_down = probe_portal_dbus_chooser(
                dbus_address=f"unix:path={os.path.join(root, 'missing-bus')}",
                runtime_dir=root,
                root_prefix=root,
            )
            self.assertEqual(portal_down.status, STATUS_FAIL)
            self.assertEqual(portal_down.remediation_id, "portal_dbus_down")


class TestGpuProbes(unittest.TestCase):
    def test_device_nodes_software_info_and_present(self) -> None:
        with tempfile.TemporaryDirectory() as dev_root:
            res_empty = probe_device_nodes(dev_root=dev_root)
            self.assertEqual(res_empty.status, STATUS_INFO)

            os.makedirs(os.path.join(dev_root, "dma_heap"), exist_ok=True)
            open(os.path.join(dev_root, "mali0"), "wb").close()
            open(os.path.join(dev_root, "dma_heap", "system"), "wb").close()
            open(os.path.join(dev_root, "dma_heap", "system-uncached"), "wb").close()
            res_ok = probe_device_nodes(dev_root=dev_root)
            self.assertEqual(res_ok.status, STATUS_PASS)
            self.assertIn("/dev/mali0", res_ok.metrics["readable_gpu"])
            self.assertTrue(res_ok.metrics["mali_kbase_ready"])
            self.assertTrue(res_ok.metrics["dma_heap_uncached"])

    def test_icd_zink_shim_panvk_dri3_and_bad_shim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = os.path.join(td, "rt")
            icd_dir = os.path.join(td, "icd.d")
            os.makedirs(rt_dir)
            os.makedirs(icd_dir)

            fake_so = os.path.join(td, "libvulkan_panfrost.so")
            open(fake_so, "wb").close()
            icd_json = os.path.join(icd_dir, "panfrost_icd.json")
            with open(icd_json, "w", encoding="utf-8") as fh:
                json.dump({"ICD": {"library_path": fake_so}}, fh)

            # wl-dmabuf exists + PANVK_KBASE_DRI3=1 -> PASS
            open(os.path.join(rt_dir, "wl-dmabuf"), "wb").close()
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_json, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_ok = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_ok.status, STATUS_PASS, res_ok.detail)

            # wl-dmabuf exists + PANVK_KBASE_DRI3 unset -> WARN mismatch
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_json}, clear=False):
                os.environ.pop("PANVK_KBASE_DRI3", None)
                res_warn = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_warn.status, STATUS_WARN)
            self.assertEqual(res_warn.remediation_id, "panvk_dri3_mismatch")

            # Missing ICD file -> FAIL
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": os.path.join(td, "missing.json")}, clear=False):
                res_miss = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_miss.status, STATUS_FAIL)
            self.assertEqual(res_miss.remediation_id, "vk_icd_missing")

            # Corrupt libzinkkopper.so -> FAIL
            with open(os.path.join(rt_dir, "libzinkkopper.so"), "wb") as fh:
                fh.write(b"not an elf shared object")
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_json, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_shim = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_shim.status, STATUS_FAIL)
            self.assertEqual(res_shim.remediation_id, "zinkkopper_load_failed")

    def test_icd_zink_shim_stock_mesa_no_false_panvk_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = os.path.join(td, "rt")
            icd_dir = os.path.join(td, "icd.d")
            mesa_lib = os.path.join(td, "0000-mesa-25.0", "lib")
            os.makedirs(rt_dir)
            os.makedirs(icd_dir)
            os.makedirs(mesa_lib)

            for fname, soname in (
                ("panfrost_icd.aarch64.json", "libvulkan_panfrost.so"),
                ("freedreno_icd.aarch64.json", "libvulkan_freedreno.so"),
                ("lvp_icd.aarch64.json", "libvulkan_lvp.so"),
            ):
                so_path = os.path.join(mesa_lib, soname)
                open(so_path, "wb").close()
                with open(os.path.join(icd_dir, fname), "w", encoding="utf-8") as fh:
                    json.dump({"ICD": {"library_path": so_path}}, fh)

            open(os.path.join(rt_dir, "wl-dmabuf"), "wb").close()

            # Default stock Mesa + wl-dmabuf + no PANVK_KBASE_DRI3 -> PASS (must NOT warn panvk_dri3_mismatch).
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VK_DRIVER_FILES", None)
                os.environ.pop("VK_ICD_FILENAMES", None)
                os.environ.pop("PANVK_KBASE_DRI3", None)
                res_stock = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_stock.status, STATUS_PASS, res_stock.detail)
            self.assertNotEqual(res_stock.remediation_id, "panvk_dri3_mismatch")

            # Explicit .oronix-gpu-driver pointing to panfrost_icd.* -> DOES warn panvk_dri3_mismatch.
            marker = os.path.join(icd_dir, ".oronix-gpu-driver")
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write("panfrost_icd.aarch64.json\n")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VK_DRIVER_FILES", None)
                os.environ.pop("VK_ICD_FILENAMES", None)
                os.environ.pop("PANVK_KBASE_DRI3", None)
                res_marker = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_marker.status, STATUS_WARN)
            self.assertEqual(res_marker.remediation_id, "panvk_dri3_mismatch")
            os.unlink(marker)

            # Resolved library_path containing -panvk-oronix- -> DOES warn panvk_dri3_mismatch.
            panvk_lib = os.path.join(td, "abcd-panvk-oronix-1.0", "lib")
            os.makedirs(panvk_lib)
            panvk_so = os.path.join(panvk_lib, "libvulkan_panfrost.so")
            open(panvk_so, "wb").close()
            with open(os.path.join(icd_dir, "panfrost_icd.aarch64.json"), "w", encoding="utf-8") as fh:
                json.dump({"ICD": {"library_path": panvk_so}}, fh)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VK_DRIVER_FILES", None)
                os.environ.pop("VK_ICD_FILENAMES", None)
                os.environ.pop("PANVK_KBASE_DRI3", None)
                res_store = probe_icd_zink_shim(runtime_dir=rt_dir, icd_dir=icd_dir)
            self.assertEqual(res_store.status, STATUS_WARN)
            self.assertEqual(res_store.remediation_id, "panvk_dri3_mismatch")

    def _build_minimal_elf64_with_rodata(self, rodata: bytes, extra_text: bytes = b"") -> bytes:
        """Build a minimal 64-bit little-endian ELF containing .text, .rodata, and .shstrtab."""
        shstrtab = b"\x00.text\x00.rodata\x00.shstrtab\x00"
        text_off = 64
        rodata_off = text_off + len(extra_text)
        shstr_off = rodata_off + len(rodata)
        shoff = (shstr_off + len(shstrtab) + 7) & ~7
        pad = b"\x00" * (shoff - (shstr_off + len(shstrtab)))

        # ELF64 header (64 bytes): e_shoff at 40, e_shentsize=64, e_shnum=4, e_shstrndx=3
        ehdr = bytearray(64)
        ehdr[0:16] = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
        struct.pack_into("<HHIQQQIHHHHHH", ehdr, 16, 3, 183, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 4, 3)

        def _shdr(name_off: int, sh_type: int, off: int, sz: int) -> bytes:
            return struct.pack("<IIQQQQIIQQ", name_off, sh_type, 0, 0, off, sz, 0, 0, 1, 0)

        shdrs = (
            _shdr(0, 0, 0, 0)  # SHT_NULL
            + _shdr(1, 1, text_off, len(extra_text))  # .text
            + _shdr(7, 1, rodata_off, len(rodata))  # .rodata
            + _shdr(15, 3, shstr_off, len(shstrtab))  # .shstrtab
        )
        return bytes(ehdr) + extra_text + rodata + shstrtab + pad + shdrs

    def test_icd_zink_shim_panvk_sync_file_fd_leak_detection_and_no_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = os.path.join(td, "rt")
            icd_dir = os.path.join(td, "icd.d")
            os.makedirs(rt_dir)
            os.makedirs(icd_dir)
            open(os.path.join(rt_dir, "wl-dmabuf"), "wb").close()

            def _write_panvk(sub: str, rodata: bytes, extra_text: bytes = b"") -> str:
                lib_dir = os.path.join(td, sub, "lib")
                os.makedirs(lib_dir, exist_ok=True)
                so_path = os.path.join(lib_dir, "libvulkan_panfrost.so")
                with open(so_path, "wb") as fh:
                    fh.write(self._build_minimal_elf64_with_rodata(rodata, extra_text=extra_text))
                icd_path = os.path.join(td, sub, "panfrost_icd.aarch64.json")
                with open(icd_path, "w", encoding="utf-8") as fh:
                    json.dump({"ICD": {"library_path": so_path}}, fh)
                return icd_path

            # 1. Real-shaped unpatched panvk-kbase-v26.3.1 on kernel 6.18 + DRI3 -> WARN panvk_sync_file_fd_leak.
            v26_rodata = (
                b"\x00Mesa 26.3.0-devel (git-795ca7ff3e, p0175, 2026-10-31)\x00"
                b"PANVK_KBASE_DRI3\x00Invalid sync_file fd: %d\x00dup() failed: %m\x00"
            )
            icd_v26 = _write_panvk(
                "abcd-panvk-oronix-universal-panvk-kbase-v26.3.1",
                v26_rodata,
                # Decoy PR #66 string placed in .text (outside .rodata) must NOT suppress detection.
                extra_text=b"\x00sync_file duplication failed: %m\x00",
            )
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v26, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_v26 = probe_icd_zink_shim(
                    runtime_dir=rt_dir,
                    icd_dir=icd_dir,
                    kernel_release="6.18.21-android17",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_v26.status, STATUS_WARN, res_v26.detail)
            self.assertEqual(res_v26.remediation_id, "panvk_sync_file_fd_leak")
            self.assertEqual(res_v26.metrics["panvk_sync_file_status"], "affected_unpatched")
            self.assertEqual(res_v26.metrics["panvk_store_tag"], "panvk-kbase-v26.3.1")
            self.assertIn("795ca7ff3e", res_v26.metrics["panvk_driver_info"])
            self.assertEqual(res_v26.metrics["rlimit_nofile_soft"], 32768)
            self.assertTrue(res_v26.remediation_en and res_v26.remediation_zh)

            # 2. Same unpatched v26.3.1 on Linux < 6.0 (no DMA_BUF_IOCTL_EXPORT_SYNC_FILE) -> PASS (no false warn).
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v26, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_k5 = probe_icd_zink_shim(
                    runtime_dir=rt_dir,
                    icd_dir=icd_dir,
                    kernel_release="5.15.148-android13",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_k5.status, STATUS_PASS, res_k5.detail)
            self.assertFalse(res_k5.metrics["kernel_dma_buf_sync_file"])

            # 3. Same unpatched v26.3.1 in wl_shm mode (no wl-dmabuf, no DRI3) -> PASS (no false warn).
            rt_shm = os.path.join(td, "rt-shm")
            os.makedirs(rt_shm)
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v26}, clear=False):
                os.environ.pop("PANVK_KBASE_DRI3", None)
                res_shm = probe_icd_zink_shim(
                    runtime_dir=rt_shm,
                    icd_dir=icd_dir,
                    kernel_release="6.18.21-android17",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_shm.status, STATUS_PASS, res_shm.detail)

            # 4. Upstream v27.0.0 without PR #66 -> WARN panvk_sync_file_fd_leak.
            v27_unpatched = (
                b"\x00Mesa 27.0.0-devel (git-fd636af89c)\x00"
                b"PANVK_KBASE_DRI3\x00Invalid sync_file fd: %d\x00dup() failed: %m\x00"
            )
            icd_v27_bad = _write_panvk("ef01-panvk-oronix-universal-panvk-kbase-v27.0.0", v27_unpatched)
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v27_bad, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_v27_bad = probe_icd_zink_shim(
                    runtime_dir=rt_dir,
                    icd_dir=icd_dir,
                    kernel_release="6.18.21-android17",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_v27_bad.status, STATUS_WARN, res_v27_bad.detail)
            self.assertEqual(res_v27_bad.remediation_id, "panvk_sync_file_fd_leak")

            # 5. Patched v27.0.0 + PR #66 (even with same git-fd636af89c!) -> PASS, sync_file_status='patched'.
            v27_patched = (
                b"\x00Mesa 27.0.0-devel (git-fd636af89c)\x00"
                b"PANVK_KBASE_DRI3\x00Invalid sync_file fd: %d\x00sync_file duplication failed: %m\x00"
            )
            icd_v27_ok = _write_panvk("ef02-panvk-oronix-universal-panvk-kbase-v27.0.0-oronix.1", v27_patched)
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v27_ok, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_v27_ok = probe_icd_zink_shim(
                    runtime_dir=rt_dir,
                    icd_dir=icd_dir,
                    kernel_release="6.18.21-android17",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_v27_ok.status, STATUS_PASS, res_v27_ok.detail)
            self.assertEqual(res_v27_ok.metrics["panvk_sync_file_status"], "patched")

            # 6. Future upstream v27.0.1 with alternative fix (no PR #66 string, new git sha) -> PASS (no false positive).
            v27_1_alt = (
                b"\x00Mesa 27.0.1-devel (git-a1b2c3d4e5)\x00"
                b"PANVK_KBASE_DRI3\x00Invalid sync_file fd: %d\x00dup() failed: %m\x00"
            )
            icd_v27_1 = _write_panvk("ef03-panvk-oronix-universal-panvk-kbase-v27.0.1", v27_1_alt)
            with mock.patch.dict(os.environ, {"VK_DRIVER_FILES": icd_v27_1, "PANVK_KBASE_DRI3": "1"}, clear=False):
                res_v27_1 = probe_icd_zink_shim(
                    runtime_dir=rt_dir,
                    icd_dir=icd_dir,
                    kernel_release="6.18.21-android17",
                    nofile_limit=(32768, 32768),
                )
            self.assertEqual(res_v27_1.status, STATUS_PASS, res_v27_1.detail)
            self.assertEqual(res_v27_1.metrics["panvk_sync_file_status"], "unknown")

            # 7. _inspect_panvk_binary directly reads ELF .rodata cleanly.
            bin_meta = _inspect_panvk_binary(os.path.join(td, "ef02-panvk-oronix-universal-panvk-kbase-v27.0.0-oronix.1", "lib", "libvulkan_panfrost.so"))
            self.assertTrue(bin_meta["scanned"])
            self.assertTrue(bin_meta["is_kbase"])
            self.assertTrue(bin_meta["has_pr66_marker"])
            self.assertEqual(bin_meta["git_sha"], "fd636af89c")

    def test_vulkan_egl_surfaces_driver_info_from_vulkaninfo(self) -> None:
        sample_out = (
            "Devices:\n"
            "========\n"
            "GPU0:\n"
            "\tapiVersion         = 1.4.363\n"
            "\tdriverVersion      = 26.3.0\n"
            "\tdeviceType         = PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU\n"
            "\tdeviceName         = Mali-G925-Immortalis MC16 (Panfrost)\n"
            "\tdriverName         = panvk\n"
            "\tdriverInfo         = Mesa 26.3.0-devel (git-795ca7ff3e, p0175, 2026-10-31)\n"
        )
        fake_proc = mock.Mock(returncode=0, stdout=sample_out, stderr="")
        with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/vulkaninfo" if name == "vulkaninfo" else None), \
             mock.patch("subprocess.run", return_value=fake_proc), \
             mock.patch("oronix_doctor.probes.gpu_probes._probe_egl_via_ctypes", return_value={"source": "ctypes", "ok": False, "error": "headless", "loader_missing": False}):
            res = probe_vulkan_egl()
        self.assertEqual(res.status, STATUS_PASS, res.detail)
        self.assertEqual(res.metrics["vk_driver_name"], "panvk")
        self.assertEqual(res.metrics["vk_driver_info"], "Mesa 26.3.0-devel (git-795ca7ff3e, p0175, 2026-10-31)")
        self.assertEqual(res.metrics["vk_driver_version"], "26.3.0")
        self.assertIn("git-795ca7ff3e", res.detail)

    def test_vulkan_egl_ctypes_env_override_and_loader_missing_info(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_vk = os.path.join(td, "libvulkan.so.1")
            fake_egl = os.path.join(td, "libEGL.so.1")
            open(fake_vk, "wb").close()
            open(fake_egl, "wb").close()

            calls_vk: list[str] = []

            def fail_cdll(path: str) -> object:
                calls_vk.append(path)
                raise OSError("not found")

            with mock.patch.dict(os.environ, {"ORONIX_DOCTOR_LIBVULKAN": fake_vk}, clear=False):
                with mock.patch("ctypes.CDLL", side_effect=fail_cdll):
                    out_vk = _probe_vulkan_via_ctypes()
            self.assertEqual(calls_vk, [fake_vk, "libvulkan.so.1"])
            self.assertTrue(out_vk.get("loader_missing"))

            calls_egl: list[str] = []

            def fail_egl_cdll(path: str) -> object:
                calls_egl.append(path)
                raise OSError("not found")

            with mock.patch.dict(os.environ, {"ORONIX_DOCTOR_LIBEGL": fake_egl}, clear=False):
                with mock.patch("ctypes.CDLL", side_effect=fail_egl_cdll):
                    out_egl = _probe_egl_via_ctypes()
            self.assertEqual(calls_egl, [fake_egl, "libEGL.so.1"])
            self.assertTrue(out_egl.get("loader_missing"))

        # Missing loaders + WAYLAND_DISPLAY set + no hardware VK_DRIVER_FILES -> INFO (not FAIL).
        with mock.patch("shutil.which", return_value=None), mock.patch("ctypes.CDLL", side_effect=OSError("missing")):
            with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False):
                os.environ.pop("VK_DRIVER_FILES", None)
                os.environ.pop("VK_ICD_FILENAMES", None)
                res_info = probe_vulkan_egl()
            self.assertEqual(res_info.status, STATUS_INFO)
            self.assertEqual(res_info.remediation_id, "gpu_loader_unavailable")

            # With explicit hardware VK_DRIVER_FILES -> still FAIL.
            with mock.patch.dict(
                os.environ,
                {"WAYLAND_DISPLAY": "wayland-0", "VK_DRIVER_FILES": "/run/opengl-driver/share/vulkan/icd.d/freedreno_icd.aarch64.json"},
                clear=False,
            ):
                res_fail = probe_vulkan_egl()
            self.assertEqual(res_fail.status, STATUS_FAIL)

    def test_vulkan_egl_probe_isolated_does_not_crash(self) -> None:
        rep = run_probes(probe_ids=["gpu.vulkan_egl_probe"])
        self.assertEqual(len(rep.results), 1)
        self.assertIn(rep.results[0].status, (STATUS_PASS, STATUS_INFO, STATUS_WARN, STATUS_FAIL))


class TestDisplayProbes(unittest.TestCase):
    def test_wayland_v3_dmabuf_strict_bind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "wayland-test")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            observed: dict[str, object] = {"dmabuf_bind_ver": None, "dmabuf_ops": []}

            def _serve() -> None:
                conn, _ = srv.accept()
                conn.settimeout(2.0)
                try:
                    reg_id = 0
                    dmabuf_id = 0
                    while True:
                        try:
                            hdr = _recv_exact(conn, 8)
                        except EOFError:
                            break
                        obj_id, size_op = struct.unpack("=II", hdr)
                        total = size_op >> 16
                        op = size_op & 0xFFFF
                        payload = _recv_exact(conn, total - 8) if total > 8 else b""

                        if obj_id == 1 and op == 1:  # get_registry
                            (reg_id,) = struct.unpack("=I", payload)
                            # Advertise zwp_linux_dmabuf_v1 version 4 to ensure client caps bind at 3!
                            for gname, iface, ver in (
                                (1, "wl_compositor", 6),
                                (2, "wl_shm", 1),
                                (10, "zwp_text_input_manager_v3", 1),
                                (11, "zwp_primary_selection_device_manager_v1", 1),
                                (12, "zwp_pointer_constraints_v1", 1),
                                (20, "zwp_linux_dmabuf_v1", 4),
                            ):
                                body = struct.pack("=I", gname) + _wl_pack_str(iface) + struct.pack("=I", ver)
                                conn.sendall(_wl_pack_msg(reg_id, 0, body))
                        elif obj_id == 1 and op == 0:  # sync
                            (cb_id,) = struct.unpack("=I", payload)
                            conn.sendall(_wl_pack_msg(cb_id, 0, struct.pack("=I", 1)))
                        elif obj_id == reg_id and op == 0:  # bind
                            (gname,) = struct.unpack_from("=I", payload, 0)
                            iface, off = _wl_unpack_str(payload, 4)
                            ver, nid = struct.unpack_from("=II", payload, off)
                            if iface == "zwp_linux_dmabuf_v1":
                                observed["dmabuf_bind_ver"] = ver
                                dmabuf_id = nid
                                xr24 = 0x34325258
                                conn.sendall(_wl_pack_msg(dmabuf_id, 0, struct.pack("=I", xr24)))
                                mod_hi = WLGPU_MOD_QCOM_COMPRESSED >> 32
                                mod_lo = WLGPU_MOD_QCOM_COMPRESSED & 0xFFFFFFFF
                                conn.sendall(_wl_pack_msg(dmabuf_id, 1, struct.pack("=III", xr24, mod_hi, mod_lo)))
                                conn.sendall(
                                    _wl_pack_msg(dmabuf_id, 1, struct.pack("=III", xr24, 0, DRM_FORMAT_MOD_LINEAR))
                                )
                        elif obj_id == dmabuf_id:
                            observed["dmabuf_ops"].append(op)
                            if op == 0:  # destroy
                                break
                finally:
                    conn.close()
                    srv.close()

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            res = probe_wayland_globals_dmabuf(runtime_dir=td, wayland_display="wayland-test")
            th.join(timeout=2.0)

            self.assertEqual(res.status, STATUS_PASS, res.detail)
            self.assertEqual(observed["dmabuf_bind_ver"], 3)
            self.assertEqual(observed["dmabuf_ops"], [0])  # only destroy, never v4 get_default_feedback
            self.assertEqual(res.metrics["dmabuf_ver"], 3)
            self.assertIn("XR24", res.metrics["dmabuf_formats"])
            self.assertTrue(res.metrics["dmabuf_linear"])
            self.assertTrue(res.metrics["dmabuf_ubwc"])
            self.assertTrue(res.metrics["has_text_input_v3"])
            self.assertTrue(res.metrics["has_primary_selection"])
            self.assertTrue(res.metrics["has_pointer_constraints"])

    def test_xwayland_handshake_ok_and_auth_warn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_dir = os.path.join(td, "x11")
            os.makedirs(sock_dir)
            sock_path = os.path.join(sock_dir, "X42")
            with open(os.path.join(td, "xwayland-display"), "w", encoding="utf-8") as fh:
                fh.write(":42\n")

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(2)
            req_bytes: list[bytes] = []

            def _serve_x11() -> None:
                # Client 1: success (byte 0 == 1)
                c1, _ = srv.accept()
                req_bytes.append(_recv_exact(c1, 12))
                c1.sendall(struct.pack("<BBHHH", 1, 0, 11, 0, 0))
                c1.close()
                # Client 2: auth required (byte 0 == 0)
                c2, _ = srv.accept()
                _recv_exact(c2, 12)
                reason = b"Authorization required"
                pad = (-len(reason)) & 3
                c2.sendall(struct.pack("<BBHHH", 0, len(reason), 11, 0, (len(reason) + pad) // 4) + reason + b"\x00" * pad)
                c2.close()
                srv.close()

            th = threading.Thread(target=_serve_x11, daemon=True)
            th.start()

            res_ok = probe_xwayland_display(runtime_dir=td, display_env=":42", x11_sock_dir=sock_dir)
            res_auth = probe_xwayland_display(runtime_dir=td, display_env=":42", x11_sock_dir=sock_dir)
            th.join(timeout=2.0)

            self.assertEqual(req_bytes[0], b"l\x00\x0b\x00\x00\x00\x00\x00\x00\x00\x00\x00")
            self.assertEqual(res_ok.status, STATUS_PASS, res_ok.detail)
            self.assertEqual(res_auth.status, STATUS_WARN)
            self.assertEqual(res_auth.remediation_id, "x11_auth_required")


class TestIoAndPortalProbes(unittest.TestCase):
    def test_pulse_server_parser(self) -> None:
        self.assertEqual(parse_pulse_server("tcp:127.0.0.1:4713"), ("tcp", ("127.0.0.1", 4713)))
        self.assertEqual(parse_pulse_server("127.0.0.1:4714"), ("tcp", ("127.0.0.1", 4714)))
        self.assertEqual(parse_pulse_server("unix:/tmp/pa.sock"), ("unix", "/tmp/pa.sock"))

    def test_audio_pulse_tcp_auth_info_and_beep(self) -> None:
        cookie = bytes(range(256))
        with tempfile.TemporaryDirectory() as td:
            cookie_path = os.path.join(td, "cookie")
            bad_cookie_path = os.path.join(td, "bad_cookie")
            short_cookie_path = os.path.join(td, "short_cookie")
            with open(cookie_path, "wb") as fh:
                fh.write(cookie)
            with open(bad_cookie_path, "wb") as fh:
                fh.write(bytes([0xAA]) * PA_COOKIE_LEN)
            with open(short_cookie_path, "wb") as fh:
                fh.write(b"short")

            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            port = srv.getsockname()[1]
            srv.listen(4)
            pcm_received = [0]

            def _handle_client(conn: socket.socket) -> None:
                conn.settimeout(2.0)
                try:
                    while True:
                        try:
                            hdr = _recv_exact(conn, PA_DESC_BYTES)
                        except EOFError:
                            break
                        plen, chan, _, _, _ = struct.unpack(">IIIII", hdr)
                        body = _recv_exact(conn, plen) if plen else b""
                        if chan != PA_CHAN_CTRL:
                            pcm_received[0] += len(body)
                            continue
                        # Parse cmd & tag
                        assert body[0] == ord("L") and body[5] == ord("L")
                        (cmd,) = struct.unpack_from(">I", body, 1)
                        (tag,) = struct.unpack_from(">I", body, 6)
                        if cmd == PA_CMD_AUTH:
                            # u32 ver + arb cookie
                            assert body[10] == ord("L") and body[15] == ord("x")
                            (clen,) = struct.unpack_from(">I", body, 16)
                            got_cookie = body[20 : 20 + clen]
                            if got_cookie != cookie:
                                conn.sendall(_pa_frame(_pa_u32(PA_CMD_ERROR) + _pa_u32(tag) + _pa_u32(1)))
                                break
                            conn.sendall(_pa_frame(_pa_u32(PA_CMD_REPLY) + _pa_u32(tag) + _pa_u32(PA_PROTO_VER)))
                        elif cmd == PA_CMD_GET_SERVER_INFO:
                            rep = (
                                _pa_u32(PA_CMD_REPLY)
                                + _pa_u32(tag)
                                + b"tpulseaudio\x00"
                                + b"t17.0.0-oronix\x00"
                                + b"troot\x00"
                                + b"tlocalhost\x00"
                                + b"a"
                                + struct.pack(">BBI", PA_FMT_S16LE, 2, 48000)
                                + b"toronix-sink\x00"
                                + b"N"
                                + _pa_u32(0x12345678)
                            )
                            conn.sendall(_pa_frame(rep))
                        elif cmd == PA_CMD_CREATE_PLAYBACK_STREAM:
                            conn.sendall(_pa_frame(_pa_u32(PA_CMD_REPLY) + _pa_u32(tag) + _pa_u32(0)))
                        elif cmd in (PA_CMD_DRAIN_PLAYBACK_STREAM, PA_CMD_DELETE_PLAYBACK_STREAM):
                            conn.sendall(_pa_frame(_pa_u32(PA_CMD_REPLY) + _pa_u32(tag)))
                finally:
                    conn.close()

            def _serve_loop() -> None:
                for _ in range(4):
                    conn, _ = srv.accept()
                    _handle_client(conn)
                srv.close()

            th = threading.Thread(target=_serve_loop, daemon=True)
            th.start()

            r1 = probe_audio_pulse_tcp(pulse_server=f"tcp:127.0.0.1:{port}", pulse_cookie_path=cookie_path)
            r2 = probe_audio_pulse_tcp(pulse_server=f"127.0.0.1:{port}", pulse_cookie_path=cookie_path)
            r_bad = probe_audio_pulse_tcp(pulse_server=f"tcp:127.0.0.1:{port}", pulse_cookie_path=bad_cookie_path)
            beep_ok, beep_msg = pa_play_beep_tcp(
                pulse_server=f"tcp:127.0.0.1:{port}",
                pulse_cookie_path=cookie_path,
                duration_sec=0.05,
            )
            th.join(timeout=3.0)

            self.assertEqual(r1.status, STATUS_PASS, r1.detail)
            self.assertEqual(r1.metrics["default_sink"], "oronix-sink")
            self.assertEqual(r1.metrics["server_version"], "17.0.0-oronix")
            self.assertEqual(r2.status, STATUS_PASS, r2.detail)
            self.assertEqual(r_bad.status, STATUS_FAIL)
            self.assertEqual(r_bad.remediation_id, "pulse_auth_failed")
            self.assertTrue(beep_ok, beep_msg)
            self.assertGreater(pcm_received[0], 0)

            r_short = probe_audio_pulse_tcp(pulse_server=f"tcp:127.0.0.1:{port}", pulse_cookie_path=short_cookie_path)
            self.assertEqual(r_short.status, STATUS_FAIL)
            self.assertEqual(r_short.remediation_id, "pulse_cookie_invalid")

    def test_input_vinput_ghost_and_real_gamepad(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sys_in = os.path.join(td, "sys")
            dev_in = os.path.join(td, "dev")
            os.makedirs(sys_in)
            os.makedirs(dev_in)

            def _add_ev(idx: int, name: str, key_bits: list[int], abs_bits: list[int]) -> None:
                caps = os.path.join(sys_in, f"event{idx}", "device", "capabilities")
                os.makedirs(caps, exist_ok=True)
                with open(os.path.join(sys_in, f"event{idx}", "device", "name"), "w", encoding="utf-8") as fh:
                    fh.write(name + "\n")
                with open(os.path.join(caps, "key"), "w", encoding="utf-8") as fh:
                    fh.write(_format_sysfs_bits(key_bits) + "\n")
                with open(os.path.join(caps, "abs"), "w", encoding="utf-8") as fh:
                    fh.write(_format_sysfs_bits(abs_bits) + "\n")

            # 1. Normal desktop keyboard + USB tablet + keyless/axisless switch/jack nodes -> INFO (no false WARN/gamepad)
            _add_ev(0, "AT Translated Set 2 keyboard", [1, 2, 3, 28, 30], [])
            _add_ev(9, "QEMU USB Tablet", [0x110], [0x00, 0x01])
            _add_ev(10, "Headphone Jack", [], [])
            _add_ev(11, "Lid Switch", [], [])
            r_kb = probe_input_vinput_devices(sys_input_dir=sys_in, dev_input_dir=dev_in)
            self.assertEqual(r_kb.status, STATUS_INFO, r_kb.detail)
            self.assertEqual(r_kb.metrics["gamepad_count"], 0)
            self.assertEqual(r_kb.metrics["ghost_count"], 0)

            # 2. Real gamepad -> PASS
            _add_ev(1, "Oronix Virtual Gamepad", [0x130, 0x131, 0x133, 0x134, 0x13A, 0x13B], [0x00, 0x01, 0x03, 0x04])
            r_gp = probe_input_vinput_devices(sys_input_dir=sys_in, dev_input_dir=dev_in)
            self.assertEqual(r_gp.status, STATUS_PASS)
            self.assertEqual(r_gp.metrics["gamepad_count"], 1)

            # 3. uinput-fpc ghost -> WARN
            _add_ev(2, "uinput-fpc", [0x130], [])
            r_ghost = probe_input_vinput_devices(sys_input_dir=sys_in, dev_input_dir=dev_in)
            self.assertEqual(r_ghost.status, STATUS_WARN)
            self.assertEqual(r_ghost.remediation_id, "uinput_fpc_ghost")
            self.assertEqual(r_ghost.metrics["ghost_count"], 1)

        # 4. Unnamed axis-less device with single gamepad key -> WARN
        with tempfile.TemporaryDirectory() as td:
            caps = os.path.join(td, "event0", "device", "capabilities")
            os.makedirs(caps)
            with open(os.path.join(td, "event0", "device", "name"), "w", encoding="utf-8") as fh:
                fh.write("generic-sensor\n")
            with open(os.path.join(caps, "key"), "w", encoding="utf-8") as fh:
                fh.write(_format_sysfs_bits([0x130]) + "\n")
            with open(os.path.join(caps, "abs"), "w", encoding="utf-8") as fh:
                fh.write("0\n")
            res = probe_input_vinput_devices(sys_input_dir=td, dev_input_dir=td)
            self.assertEqual(res.status, STATUS_WARN)
            self.assertEqual(res.remediation_id, "uinput_fpc_ghost")

    def test_portal_dbus_external_and_name_has_owner(self) -> None:
        self.assertEqual(parse_dbus_unix_address("unix:path=/run/user/0/bus,guid=123"), "/run/user/0/bus")

        def _build_reply(msg_type: int, serial: int, reply_serial: int, body_sig: str, body: bytes) -> bytes:
            fields = bytearray()
            if reply_serial:
                _dbus_align(fields, 8)
                fields.append(5)  # HDR_REPLY_SERIAL
                _dbus_write_sig(fields, "u")
                _dbus_align(fields, 4)
                fields.extend(struct.pack("<I", reply_serial))
            if body_sig:
                _dbus_align(fields, 8)
                fields.append(8)  # HDR_SIGNATURE
                _dbus_write_sig(fields, "g")
                _dbus_write_sig(fields, body_sig)
            msg = bytearray()
            msg.extend(b"l")
            msg.extend(bytes([msg_type, 0, 1]))
            msg.extend(struct.pack("<III", len(body), serial, len(fields)))
            msg.extend(fields)
            _dbus_align(msg, 8)
            msg.extend(body)
            return bytes(msg)

        def _read_dbus_frame(conn: socket.socket) -> tuple[int, bytes]:
            hdr = _recv_exact(conn, 16)
            body_len, serial, fields_len = struct.unpack_from("<III", hdr, 4)
            pad = (8 - (fields_len & 7)) & 7
            _recv_exact(conn, fields_len + pad)
            body = _recv_exact(conn, body_len) if body_len else b""
            return serial, body

        with tempfile.TemporaryDirectory() as td:
            bus_path = os.path.join(td, "bus")
            os.makedirs(os.path.join(td, "bin"))
            xdg_open = os.path.join(td, "bin", "xdg-open")
            with open(xdg_open, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(xdg_open, 0o755)
            open(os.path.join(td, "portal-use-android-filechooser"), "wb").close()

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(bus_path)
            srv.listen(2)
            expected_auth = f"\x00AUTH EXTERNAL {str(os.geteuid()).encode('ascii').hex().upper()}\r\n".encode("ascii")
            saw_auth: list[bytes] = []

            def _serve_dbus(owned_flags: list[bool]) -> None:
                for owned in owned_flags:
                    conn, _ = srv.accept()
                    conn.settimeout(2.0)
                    try:
                        line = bytearray()
                        while not line.endswith(b"\r\n"):
                            line.extend(_recv_exact(conn, 1))
                        saw_auth.append(bytes(line))
                        conn.sendall(b"OK 0123456789abcdef\r\n")
                        begin = bytearray()
                        while not begin.endswith(b"\r\n"):
                            begin.extend(_recv_exact(conn, 1))
                        assert bytes(begin) == b"BEGIN\r\n"

                        # 1. Hello (emit unsolicited signal first to ensure client skips it)
                        s1, _ = _read_dbus_frame(conn)
                        sig_body = bytearray()
                        _dbus_write_str(sig_body, ":1.7")
                        conn.sendall(_build_reply(4, 99, 0, "s", bytes(sig_body)))
                        conn.sendall(_build_reply(2, 100, s1, "s", bytes(sig_body)))

                        # 2. NameHasOwner("org.freedesktop.portal.Desktop")
                        s2, body2 = _read_dbus_frame(conn)
                        assert b"org.freedesktop.portal.Desktop" in body2
                        conn.sendall(_build_reply(2, 101, s2, "b", struct.pack("<I", 1 if owned else 0)))
                    finally:
                        conn.close()
                srv.close()

            th = threading.Thread(target=_serve_dbus, args=([True, False],), daemon=True)
            th.start()

            addr = f"unix:path={bus_path}"
            r_ok = probe_portal_dbus_chooser(dbus_address=addr, runtime_dir=td)
            r_no_owner = probe_portal_dbus_chooser(dbus_address=addr, runtime_dir=td)
            th.join(timeout=2.0)

            self.assertEqual(saw_auth[0], expected_auth)
            self.assertEqual(r_ok.status, STATUS_PASS, r_ok.detail)
            self.assertTrue(r_ok.metrics["portal_owned"])
            self.assertEqual(r_ok.metrics["unique_name"], ":1.7")
            self.assertTrue(r_ok.metrics["xdg_open_shim_ok"])
            self.assertTrue(r_ok.metrics["android_filechooser"])

            self.assertEqual(r_no_owner.status, STATUS_FAIL)
            self.assertEqual(r_no_owner.remediation_id, "portal_owner_missing")


class TestEnvProbe(unittest.TestCase):
    def test_nix_cache_valid_and_html_hijack(self) -> None:
        responses = {
            "/ok/nix-cache-info": (200, b"StoreDir: /nix/store\nWantMassQuery: 1\nPriority: 30\n"),
            "/hijack/nix-cache-info": (200, b"<!DOCTYPE html><html><title>Campus WiFi Login</title></html>" + b"X" * 8192),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                code, body = responses.get(self.path, (404, b"not found"))
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        try:
            with tempfile.TemporaryDirectory() as td:
                ok_conf = os.path.join(td, "ok.conf")
                with open(ok_conf, "w", encoding="utf-8") as fh:
                    fh.write(f"# comment\nsubstituters = http://127.0.0.1:{port}/ok?priority=10\n")
                self.assertEqual(parse_nix_substituters(ok_conf), [f"http://127.0.0.1:{port}/ok?priority=10"])

                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("MOZ_SHM_NO_SEALS", None)
                    r_ok = probe_env_fonts_nix_sandbox(nix_conf_path=ok_conf, check_fonts=False)
                self.assertEqual(r_ok.status, STATUS_PASS, r_ok.detail)
                self.assertTrue(r_ok.metrics["loopback_ok"])

                bad_conf = os.path.join(td, "hijack.conf")
                with open(bad_conf, "w", encoding="utf-8") as fh:
                    fh.write(f"extra-substituters += http://127.0.0.1:{port}/hijack\n")
                r_bad = probe_env_fonts_nix_sandbox(nix_conf_path=bad_conf, check_fonts=False)
                self.assertEqual(r_bad.status, STATUS_FAIL)
                self.assertEqual(r_bad.remediation_id, "nix_cache_hijacked")
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=2.0)


class TestEngineIsolationSecurityAndLab(unittest.TestCase):
    def _make_fake_python(self, td: str, body: str) -> str:
        script = os.path.join(td, "fake_py.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\nexec {sys.executable} -c {body!r} \"$@\"\n")
        os.chmod(script, 0o755)
        return script

    def test_isolated_sigsegv_sigsys_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            segv_py = self._make_fake_python(td, "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)")
            rep_segv = run_probes(probe_ids=["gpu.icd_zink_shim"], python_exe=segv_py)
            self.assertEqual(rep_segv.overall, STATUS_FAIL)
            r0 = rep_segv.results[0]
            self.assertEqual(r0.status, STATUS_FAIL)
            self.assertEqual(r0.remediation_id, "zinkkopper_relr_crash")
            self.assertEqual(r0.metrics.get("signal"), int(signal.SIGSEGV))
            self.assertTrue(r0.remediation_zh and r0.remediation_en)

            sigsys_py = self._make_fake_python(td, "import os, signal; os.kill(os.getpid(), getattr(signal, 'SIGSYS', 31))")
            rep_sys = run_probes(probe_ids=["janux.robust_list"], python_exe=sigsys_py)
            self.assertEqual(rep_sys.results[0].status, STATUS_FAIL)
            self.assertEqual(rep_sys.results[0].remediation_id, "robust_list_sigsys")

            hang_py = self._make_fake_python(td, "import time; time.sleep(5)")
            rep_to = run_probes(probe_ids=["janux.execmod"], python_exe=hang_py, timeout_sec=0.25)
            self.assertEqual(rep_to.results[0].status, STATUS_FAIL)
            self.assertEqual(rep_to.results[0].remediation_id, "probe_timeout")

    def test_run_probe_child_unknown_never_raises(self) -> None:
        res = run_probe_child("not.a.real.probe")
        self.assertEqual(res["status"], STATUS_FAIL)
        self.assertEqual(res["remediation_id"], "unknown_probe")

    def test_read_host_facts_valid_symlink_oversized_fifo_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            facts_path = os.path.join(td, "oronix-host-facts.json")

            # 1. Valid schemaVersion 1 (unknown/secret key stripped, userinfo redacted)
            with open(facts_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "schemaVersion": 1,
                        "appVersion": "0.5.4",
                        "socModel": "SM8475",
                        "gpuRenderer": "Adreno 730",
                        "sysVkProbeSummary": "token=leak123 dev=Adreno",
                        "secretLogcat": "MUST_NOT_PASS",
                    },
                    fh,
                )
            got = read_host_facts(runtime_dir=td)
            self.assertIsNotNone(got)
            assert got is not None
            self.assertEqual(got["appVersion"], "0.5.4")
            self.assertNotIn("secretLogcat", got)
            self.assertNotIn("leak123", got["sysVkProbeSummary"])

            # 2. Wrong schemaVersion (2 and boolean True) -> rejected
            for bad_ver in (2, True, "1"):
                with open(facts_path, "w", encoding="utf-8") as fh:
                    json.dump({"schemaVersion": bad_ver, "appVersion": "0.5.4"}, fh)
                self.assertIsNone(read_host_facts(runtime_dir=td))

            # 3. Oversized > 16 KiB -> rejected
            with open(facts_path, "w", encoding="utf-8") as fh:
                fh.write('{"schemaVersion":1,"socModel":"' + ("A" * 17000) + '"}')
            self.assertIsNone(read_host_facts(runtime_dir=td))

            # 4. Symlink -> rejected (O_NOFOLLOW)
            os.unlink(facts_path)
            target = os.path.join(td, "real.json")
            with open(target, "w", encoding="utf-8") as fh:
                json.dump({"schemaVersion": 1, "appVersion": "0.5.4"}, fh)
            os.symlink(target, facts_path)
            self.assertIsNone(read_host_facts(runtime_dir=td))

            # 5. FIFO -> rejected non-blocking (S_ISREG)
            os.unlink(facts_path)
            os.mkfifo(facts_path)
            self.assertIsNone(read_host_facts(runtime_dir=td))

            # 6. Non-standard JSON NaN / Infinity -> rejected
            os.unlink(facts_path)
            for bad_json in ('{"schemaVersion":1,"sdkInt":NaN}', '{"schemaVersion":1,"sdkInt":Infinity}'):
                with open(facts_path, "w", encoding="utf-8") as fh:
                    fh.write(bad_json)
                self.assertIsNone(read_host_facts(runtime_dir=td))

    def test_atomic_artifacts_and_bridge_payload_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home_dir = os.path.join(td, "home")
            rt_dir = os.path.join(td, "rt")
            os.makedirs(home_dir)
            os.makedirs(rt_dir)

            # Place a trap symlink at destination to ensure atomic replace does not overwrite symlink target.
            victim = os.path.join(td, "victim.txt")
            with open(victim, "w", encoding="utf-8") as fh:
                fh.write("UNTOUCHED")
            os.symlink(victim, os.path.join(home_dir, "oronix-doctor-latest.txt"))

            rep = run_probes(profile="janux", runtime_dir=rt_dir)
            written = write_doctor_artifacts(rep, lang="zh-CN", home_dir=home_dir, runtime_dir=rt_dir)
            self.assertIsNotNone(written["text_path"])
            self.assertIsNotNone(written["json_path"])

            # Victim must remain untouched; destination is now a regular file.
            with open(victim, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "UNTOUCHED")
            st = os.lstat(written["text_path"])
            self.assertTrue(stat.S_ISREG(st.st_mode))

            with open(written["text_path"], "rb") as fh:
                txt_raw = fh.read()
            self.assertLessEqual(len(txt_raw), 8192)
            self.assertIn(rep.code.encode("utf-8"), txt_raw)
            self.assertIn(b"NOFILE:", txt_raw)

            with open(written["json_path"], "rb") as fh:
                json_raw = fh.read()
            self.assertLessEqual(len(json_raw), 12288)
            bridge = json.loads(json_raw.decode("utf-8"))
            self.assertEqual(bridge["schemaVersion"], 1)
            self.assertEqual(bridge["code"], rep.code)
            self.assertEqual(len(bridge["items"]), len(rep.results))
            self.assertEqual(set(bridge["items"][0].keys()), {"id", "status", "summary"})

            # No temporary files left behind.
            self.assertEqual(os.listdir(home_dir), ["oronix-doctor-latest.txt"])
            self.assertEqual(os.listdir(rt_dir), ["oronix-doctor.json"])

            # Verify format_text_report enforces <= 8 KiB even with huge inputs.
            big_rep = DoctorReport.from_dict(rep.to_dict())
            big_rep.results = [
                ProbeResult(f"p.{i}", "env", STATUS_FAIL, 1, "S" * 200, "D" * 1000, "r", "E" * 300, "中" * 200)
                for i in range(40)
            ]
            self.assertLessEqual(len(format_text_report(big_rep, lang="zh-CN").encode("utf-8")), 8192)
            big_bridge = json.dumps(build_guest_bridge_payload(big_rep), ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(len(big_bridge), 12288)

    def test_allowlist_rejections_and_lab_missing_tools(self) -> None:
        with self.assertRaises(ValueError):
            run_lab_test("rm -rf /")
        with self.assertRaises(ValueError):
            run_lab_test("vkcube; id")
        with self.assertRaises(ValueError):
            run_probes(profile="nonexistent")
        with self.assertRaises(ValueError):
            run_probes(probe_ids=["evil.probe"])

        with mock.patch("shutil.which", return_value=None):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PULSE_SERVER", None)
                for lid in LAB_TESTS:
                    res = run_lab_test(lid, timeout_sec=1.0)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["status"], STATUS_SKIP)
                    self.assertTrue(res["summary_en"] and res["summary_zh"])

        # Custom probe_ids must mark report.profile == "custom" even with default profile="all".
        rep_custom = run_probes(probe_ids=["janux.execmod"])
        self.assertEqual(rep_custom.profile, "custom")

        # OSError launching vkcube / glmark2 / zenity_ime returns structured FAIL instead of raising.
        with mock.patch("shutil.which", return_value="/usr/bin/fake-tool"), mock.patch(
            "subprocess.run", side_effect=OSError("exec format error")
        ):
            for lid in ("vkcube", "glmark2", "zenity_ime"):
                res = run_lab_test(lid, timeout_sec=1.0)
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], STATUS_FAIL)
                self.assertIn("exec format error", res["output"])

    def test_lab_vkcube_command_selection_and_copy(self) -> None:
        # Unified vulkan-tools provides `vkcube` only; must pass `--wsi wayland` and keep stdout+stderr on timeout.
        with mock.patch(
            "shutil.which",
            side_effect=lambda name: "/nix/store/vt/bin/vkcube" if name == "vkcube" else None,
        ), mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(
                cmd=["vkcube"],
                timeout=1.0,
                output=b"Selected GPU 0: Mali-G710",
                stderr=b"WARNING: panvk is not conformant",
            ),
        ) as mock_run:
            res = run_lab_test("vkcube", timeout_sec=1.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], STATUS_PASS)
            self.assertIsNone(res["exit_code"])
            self.assertIn("Selected GPU 0: Mali-G710", res["output"])
            self.assertIn("WARNING: panvk is not conformant", res["output"])
            mock_run.assert_called_once()
            self.assertEqual(
                mock_run.call_args.args[0],
                ["/nix/store/vt/bin/vkcube", "--wsi", "wayland"],
            )

        # Non-zero exit (e.g. missing WAYLAND_DISPLAY) returns structured FAIL with stderr preserved.
        with mock.patch(
            "shutil.which",
            side_effect=lambda name: "/nix/store/vt/bin/vkcube" if name == "vkcube" else None,
        ), mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=["/nix/store/vt/bin/vkcube", "--wsi", "wayland"],
                returncode=1,
                stdout="",
                stderr="Cannot find Wayland display (WAYLAND_DISPLAY unset)",
            ),
        ):
            res = run_lab_test("vkcube", timeout_sec=1.0)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], STATUS_FAIL)
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("WAYLAND_DISPLAY unset", res["output"])
            self.assertIn("1", res["summary_en"])
            self.assertIn("1", res["summary_zh"])

        # Legacy `vkcube-wayland` binary must be launched directly without `--wsi wayland`.
        with mock.patch(
            "shutil.which",
            side_effect=lambda name: "/usr/bin/vkcube-wayland" if name == "vkcube-wayland" else "/usr/bin/vkcube",
        ), mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(args=["/usr/bin/vkcube-wayland"], returncode=0, stdout="", stderr=""),
        ) as mock_run:
            res = run_lab_test("vkcube", timeout_sec=1.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], STATUS_PASS)
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args.args[0], ["/usr/bin/vkcube-wayland"])

        # Missing binary copy and metadata must refer to `vkcube`, not nonexistent `vkcube-wayland`.
        with mock.patch("shutil.which", return_value=None):
            res = run_lab_test("vkcube", timeout_sec=1.0)
            self.assertEqual(res["status"], STATUS_SKIP)
            self.assertIn("vkcube", res["summary_en"])
            self.assertNotIn("vkcube-wayland", res["summary_en"])
            self.assertNotIn("vkcube-wayland", res["summary_zh"])

        self.assertNotIn("vkcube-wayland", LAB_TESTS["vkcube"]["desc_en"])
        self.assertNotIn("vkcube-wayland", LAB_TESTS["vkcube"]["desc_zh"])


if __name__ == "__main__":
    unittest.main()
