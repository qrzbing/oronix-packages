#!/usr/bin/env python3
"""Unit tests for scripts/verify_panvk_artifact.py."""

from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_panvk_artifact as verifier  # noqa: E402


def _align_up(val: int, align: int) -> int:
    return (val + align - 1) & ~(align - 1)


def _build_strtab(strings: list[str]) -> tuple[bytes, dict[str, int]]:
    buf = bytearray(b"\x00")
    offsets: dict[str, int] = {"": 0}
    for s in strings:
        if s in offsets:
            continue
        offsets[s] = len(buf)
        buf.extend(s.encode("utf-8") + b"\x00")
    return bytes(buf), offsets


def build_synthetic_elf64(
    *,
    e_type: int = verifier.ET_DYN,
    e_machine: int = verifier.EM_AARCH64,
    ei_class: int = verifier.ELFCLASS64,
    ei_data: int = verifier.ELFDATA2LSB,
    pt_load_aligns: list[int] | None = None,
    dt_needed: list[str] | None = None,
    dynsym_entries: list[tuple[str, int, int, int]] | None = None,
    rodata: bytes | None = None,
    include_rodata: bool = True,
    include_dynamic: bool = True,
    include_dynsym: bool = True,
) -> bytes:
    """Synthesize a compact, valid ELF64 binary for verifier unit tests.

    dynsym_entries items are (name, bind, vis, shndx).
    """
    if pt_load_aligns is None:
        pt_load_aligns = [16384, 16384]
    if dt_needed is None:
        dt_needed = ["libc.so", "libm.so", "libdl.so"]
    if dynsym_entries is None:
        dynsym_entries = [
            (
                "vk_icdGetInstanceProcAddr",
                verifier.STB_GLOBAL,
                verifier.STV_DEFAULT,
                1,
            )
        ]
    if rodata is None:
        rodata = (
            b"Mesa 27.0.0-devel (git-0123456789)\x00"
            b"PANVK_KBASE_DRI3\x00"
            b"sync_file duplication failed: %m\x00"
        )

    # Build .dynstr covering DT_NEEDED + .dynsym names
    dynstr_names = list(dt_needed) + [name for name, _, _, _ in dynsym_entries]
    dynstr_bytes, dynstr_off = _build_strtab(dynstr_names)

    # Build .dynamic entries
    dyn_buf = bytearray()
    for lib in dt_needed:
        dyn_buf.extend(struct.pack("<qQ", verifier.DT_NEEDED, dynstr_off[lib]))
    dyn_buf.extend(struct.pack("<qQ", verifier.DT_NULL, 0))
    dynamic_bytes = bytes(dyn_buf)

    # Build .dynsym entries (index 0 is always STN_UNDEF)
    dynsym_buf = bytearray(24)
    for name, bind, vis, shndx in dynsym_entries:
        st_info = ((bind & 0xF) << 4) | 2  # STT_FUNC
        dynsym_buf.extend(
            struct.pack("<IBBHQQ", dynstr_off[name], st_info, vis & 0x3, shndx, 0x1000, 16)
        )
    dynsym_bytes = bytes(dynsym_buf)

    # Section specs: (name, sh_type, sh_flags, data, sh_link_name, sh_entsize)
    sec_specs: list[tuple[str, int, int, bytes, str | None, int]] = []
    if include_rodata:
        sec_specs.append((".rodata", 1, 2, rodata, None, 0))
    sec_specs.append((".dynstr", 3, 2, dynstr_bytes, None, 0))
    if include_dynamic:
        sec_specs.append((".dynamic", verifier.SHT_DYNAMIC, 3, dynamic_bytes, ".dynstr", 16))
    if include_dynsym:
        sec_specs.append((".dynsym", verifier.SHT_DYNSYM, 2, dynsym_bytes, ".dynstr", 24))

    shstr_names = [spec[0] for spec in sec_specs] + [".shstrtab"]
    shstr_bytes, shstr_off = _build_strtab(shstr_names)
    sec_specs.append((".shstrtab", 3, 0, shstr_bytes, None, 0))

    # Map section name -> index (index 0 is SHT_NULL)
    sec_index = {spec[0]: idx + 1 for idx, spec in enumerate(sec_specs)}
    shstrndx = sec_index[".shstrtab"]

    ehdr_size = 64
    ph_entsize = 56
    phnum = len(pt_load_aligns)
    phoff = ehdr_size if phnum > 0 else 0

    cursor = _align_up(ehdr_size + phnum * ph_entsize, 16)
    sec_offsets: list[int] = []
    sec_blobs = bytearray()
    sec_base = cursor
    for _name, _stype, _sflags, data, _link, _entsize in sec_specs:
        aligned = _align_up(cursor, 8)
        sec_blobs.extend(b"\x00" * (aligned - cursor))
        cursor = aligned
        sec_offsets.append(cursor)
        sec_blobs.extend(data)
        cursor += len(data)

    shoff = _align_up(cursor, 8)
    pad_before_sh = b"\x00" * (shoff - cursor)

    # Assemble ELF header
    e_ident = bytearray(16)
    e_ident[0:4] = verifier.ELF_MAGIC
    e_ident[4] = ei_class
    e_ident[5] = ei_data
    e_ident[6] = 1  # EV_CURRENT

    sh_entsize = 64
    shnum = 1 + len(sec_specs)
    ehdr = bytes(e_ident) + struct.pack(
        "<HHIQQQIHHHHHH",
        e_type,
        e_machine,
        1,  # EV_CURRENT
        0,  # e_entry
        phoff,
        shoff,
        0,  # e_flags
        ehdr_size,
        ph_entsize,
        phnum,
        sh_entsize,
        shnum,
        shstrndx,
    )

    # Assemble program headers
    ph_buf = bytearray()
    for idx, align in enumerate(pt_load_aligns):
        vaddr = idx * max(align, 0x1000)
        ph_buf.extend(
            struct.pack(
                "<IIQQQQQQ",
                verifier.PT_LOAD,
                5 if idx == 0 else 6,
                0,
                vaddr,
                vaddr,
                sec_base + len(sec_blobs),
                sec_base + len(sec_blobs),
                align,
            )
        )

    # Assemble section headers (index 0 = NULL)
    sh_buf = bytearray(64)
    for idx, (name, stype, sflags, data, link_name, entsize) in enumerate(sec_specs):
        sh_link = sec_index[link_name] if link_name else 0
        sh_buf.extend(
            struct.pack(
                "<IIQQQQIIQQ",
                shstr_off[name],
                stype,
                sflags,
                sec_offsets[idx],
                sec_offsets[idx],
                len(data),
                sh_link,
                0,
                8,
                entsize,
            )
        )

    pad_after_ph = b"\x00" * (sec_base - (ehdr_size + len(ph_buf)))
    return ehdr + bytes(ph_buf) + pad_after_ph + bytes(sec_blobs) + pad_before_sh + bytes(sh_buf)


class TestPanvkArtifactVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-panvk-verify-")
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_so(self, name: str, data: bytes) -> Path:
        p = self.tmp_path / name
        p.write_bytes(data)
        return p

    def _write_zip(self, name: str, files: dict[str, bytes]) -> Path:
        p = self.tmp_path / name
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname, content in files.items():
                zf.writestr(fname, content)
        return p

    def test_valid_host_so_and_zip_pass(self) -> None:
        so_bytes = build_synthetic_elf64(
            pt_load_aligns=[16384, 65536],
            dt_needed=["libc.so", "libm.so", "libdl.so", "liblog.so"],
        )
        so_path = self._write_so("host.so", so_bytes)
        rep = verifier.verify_artifact(so_path, "host")
        self.assertTrue(rep.ok, rep.errors)
        self.assertEqual(rep.details["ptLoadAlignments"], [16384, 65536])

        meta = {
            "schemaVersion": 1,
            "name": "Mesa-PanVK-27.0.0-devel",
            "libraryName": "libvulkan_panfrost.so",
            "minApi": 29,
        }
        zip_path = self._write_zip(
            "Mesa-PanVK-Android-panvk-kbase-v27.0.0-oronix.1-adrenotools.zip",
            {
                "libvulkan_panfrost.so": so_bytes,
                "meta.json": json.dumps(meta).encode("utf-8"),
            },
        )
        zrep = verifier.verify_artifact(zip_path, "host")
        self.assertTrue(zrep.ok, zrep.errors)

    def test_valid_guest_so_and_zip_pass(self) -> None:
        so_bytes = build_synthetic_elf64(
            pt_load_aligns=[4096, 4096],
            dt_needed=["libc.so.6", "libm.so.6", "libdrm.so.2", "libwayland-client.so.0"],
        )
        so_path = self._write_so("guest.so", so_bytes)
        rep = verifier.verify_artifact(so_path, "guest")
        self.assertTrue(rep.ok, rep.errors)

        icd = {
            "file_format_version": "1.0.0",
            "ICD": {"library_path": "libvulkan_panfrost.so", "api_version": "1.4.363"},
        }
        zip_path = self._write_zip(
            "Mesa-PanVK-panvk-kbase-v27.0.0-oronix.1-EMULATOR.zip",
            {
                "libvulkan_panfrost.so": so_bytes,
                "panfrost_icd.aarch64.json": json.dumps(icd).encode("utf-8"),
            },
        )
        zrep = verifier.verify_artifact(zip_path, "guest")
        self.assertTrue(zrep.ok, zrep.errors)

    def test_reject_missing_pr66_marker(self) -> None:
        so_path = self._write_so(
            "missing_pr66.so",
            build_synthetic_elf64(rodata=b"PANVK_KBASE_DRI3\x00some other strings\x00"),
        )
        rep = verifier.verify_artifact(so_path, "host")
        self.assertFalse(rep.ok)
        self.assertTrue(
            any("sync_file duplication failed: %m" in e for e in rep.errors),
            rep.errors,
        )

    def test_reject_missing_kbase_dri3_marker(self) -> None:
        so_path = self._write_so(
            "missing_dri3.so",
            build_synthetic_elf64(rodata=b"sync_file duplication failed: %m\x00"),
        )
        rep = verifier.verify_artifact(so_path, "host")
        self.assertFalse(rep.ok)
        self.assertTrue(any("PANVK_KBASE_DRI3" in e for e in rep.errors), rep.errors)

    def test_reject_leftover_dup_failed_marker(self) -> None:
        so_path = self._write_so(
            "leftover_dup.so",
            build_synthetic_elf64(
                rodata=(
                    b"PANVK_KBASE_DRI3\x00"
                    b"sync_file duplication failed: %m\x00"
                    b"dup() failed: %m\x00"
                )
            ),
        )
        rep = verifier.verify_artifact(so_path, "host")
        self.assertFalse(rep.ok)
        self.assertTrue(any("dup() failed: %m" in e for e in rep.errors), rep.errors)

    def test_rodata_streaming_across_chunk_boundary(self) -> None:
        # Force markers to straddle a tiny 64-byte streaming chunk boundary
        pad_a = b"A" * 56
        pad_b = b"B" * 58
        rodata_ok = pad_a + b"sync_file duplication failed: %m" + pad_b + b"PANVK_KBASE_DRI3"
        so_ok = self._write_so("chunk_ok.so", build_synthetic_elf64(rodata=rodata_ok))
        rep_ok = verifier.verify_artifact(so_ok, "host", rodata_chunk_size=64)
        self.assertTrue(rep_ok.ok, rep_ok.errors)

        rodata_bad = rodata_ok + (b"C" * 57) + b"dup() failed: %m"
        so_bad = self._write_so("chunk_bad.so", build_synthetic_elf64(rodata=rodata_bad))
        rep_bad = verifier.verify_artifact(so_bad, "host", rodata_chunk_size=64)
        self.assertFalse(rep_bad.ok)
        self.assertTrue(any("dup() failed: %m" in e for e in rep_bad.errors), rep_bad.errors)

    def test_reject_4kb_pt_load_on_host(self) -> None:
        so_path = self._write_so(
            "host_4k.so",
            build_synthetic_elf64(pt_load_aligns=[16384, 4096]),
        )
        rep = verifier.verify_artifact(so_path, "host")
        self.assertFalse(rep.ok)
        self.assertTrue(any("16 KiB" in e or "16384" in e for e in rep.errors), rep.errors)

    def test_reject_wrong_libc_host_and_guest(self) -> None:
        # Host linking glibc libc.so.6
        host_glibc = self._write_so(
            "host_glibc.so",
            build_synthetic_elf64(dt_needed=["libc.so.6", "libm.so.6"]),
        )
        rep1 = verifier.verify_artifact(host_glibc, "host")
        self.assertFalse(rep1.ok)
        self.assertTrue(any("libc.so.6" in e for e in rep1.errors), rep1.errors)
        self.assertTrue(any("missing Bionic libc.so" in e for e in rep1.errors), rep1.errors)

        # Host linking both libc.so and libc.so.6
        host_both = self._write_so(
            "host_both.so",
            build_synthetic_elf64(dt_needed=["libc.so", "libc.so.6"]),
        )
        rep2 = verifier.verify_artifact(host_both, "host")
        self.assertFalse(rep2.ok)
        self.assertTrue(any("libc.so.6" in e for e in rep2.errors), rep2.errors)

        # Host directly linking libX11
        host_x11 = self._write_so(
            "host_x11.so",
            build_synthetic_elf64(dt_needed=["libc.so", "libX11.so.6"]),
        )
        rep_x11 = verifier.verify_artifact(host_x11, "host")
        self.assertFalse(rep_x11.ok)
        self.assertTrue(any("X11" in e for e in rep_x11.errors), rep_x11.errors)

        # Guest linking Bionic libc.so
        guest_bionic = self._write_so(
            "guest_bionic.so",
            build_synthetic_elf64(dt_needed=["libc.so", "libm.so"]),
        )
        rep3 = verifier.verify_artifact(guest_bionic, "guest")
        self.assertFalse(rep3.ok)
        self.assertTrue(any("libc.so.6" in e for e in rep3.errors), rep3.errors)
        self.assertTrue(any("Bionic libc.so" in e for e in rep3.errors), rep3.errors)

        # Guest linking both libc.so.6 and libc.so
        guest_both = self._write_so(
            "guest_both.so",
            build_synthetic_elf64(dt_needed=["libc.so.6", "libc.so"]),
        )
        rep4 = verifier.verify_artifact(guest_both, "guest")
        self.assertFalse(rep4.ok)
        self.assertTrue(any("Bionic libc.so" in e for e in rep4.errors), rep4.errors)

    def test_reject_missing_or_unexported_vk_icd_symbol(self) -> None:
        cases = [
            ("absent", [("some_other_sym", verifier.STB_GLOBAL, verifier.STV_DEFAULT, 1)]),
            ("undef", [("vk_icdGetInstanceProcAddr", verifier.STB_GLOBAL, verifier.STV_DEFAULT, 0)]),
            ("local", [("vk_icdGetInstanceProcAddr", 0, verifier.STV_DEFAULT, 1)]),
            ("hidden", [("vk_icdGetInstanceProcAddr", verifier.STB_GLOBAL, 2, 1)]),
        ]
        for label, syms in cases:
            with self.subTest(label=label):
                so_path = self._write_so(
                    f"sym_{label}.so",
                    build_synthetic_elf64(dynsym_entries=syms),
                )
                rep = verifier.verify_artifact(so_path, "host")
                self.assertFalse(rep.ok)
                self.assertTrue(
                    any("vk_icdGetInstanceProcAddr" in e for e in rep.errors),
                    rep.errors,
                )

    def test_reject_wrong_elf_machine_or_type(self) -> None:
        x86_so = self._write_so(
            "x86.so",
            build_synthetic_elf64(e_machine=62),
        )
        rep = verifier.verify_artifact(x86_so, "host")
        self.assertFalse(rep.ok)
        self.assertTrue(any("EM_AARCH64" in e for e in rep.errors), rep.errors)

        exec_elf = self._write_so(
            "exec.elf",
            build_synthetic_elf64(e_type=2),
        )
        rep2 = verifier.verify_artifact(exec_elf, "host")
        self.assertFalse(rep2.ok)
        self.assertTrue(any("ET_DYN" in e for e in rep2.errors), rep2.errors)

        garbage = self._write_so("garbage.so", b"not-an-elf" * 20)
        rep3 = verifier.verify_artifact(garbage, "host")
        self.assertFalse(rep3.ok)
        self.assertTrue(any("Not an ELF file" in e for e in rep3.errors), rep3.errors)

    def test_zip_metadata_validations(self) -> None:
        host_so = build_synthetic_elf64()
        guest_so = build_synthetic_elf64(
            pt_load_aligns=[4096],
            dt_needed=["libc.so.6"],
        )

        # Host missing meta.json
        z1 = self._write_zip("host_no_meta.zip", {"libvulkan_panfrost.so": host_so})
        r1 = verifier.verify_artifact(z1, "host")
        self.assertFalse(r1.ok)
        self.assertTrue(any("meta.json" in e for e in r1.errors), r1.errors)

        # Host wrong libraryName and minApi > 29
        bad_meta = {"libraryName": "libvulkan_freedreno.so", "minApi": 30}
        z2 = self._write_zip(
            "host_bad_meta.zip",
            {
                "libvulkan_panfrost.so": host_so,
                "meta.json": json.dumps(bad_meta).encode("utf-8"),
            },
        )
        r2 = verifier.verify_artifact(z2, "host")
        self.assertFalse(r2.ok)
        self.assertTrue(any("libraryName" in e for e in r2.errors), r2.errors)
        self.assertTrue(any("minApi" in e for e in r2.errors), r2.errors)

        # Host boolean minApi rejected
        bool_meta = {"libraryName": "libvulkan_panfrost.so", "minApi": True}
        z3 = self._write_zip(
            "host_bool_api.zip",
            {
                "libvulkan_panfrost.so": host_so,
                "meta.json": json.dumps(bool_meta).encode("utf-8"),
            },
        )
        r3 = verifier.verify_artifact(z3, "host")
        self.assertFalse(r3.ok)
        self.assertTrue(any("minApi" in e for e in r3.errors), r3.errors)

        # Guest missing panfrost_icd*.json
        z4 = self._write_zip("guest_no_icd.zip", {"libvulkan_panfrost.so": guest_so})
        r4 = verifier.verify_artifact(z4, "guest")
        self.assertFalse(r4.ok)
        self.assertTrue(any("panfrost_icd*.json" in e for e in r4.errors), r4.errors)

        # Guest missing libvulkan_panfrost.so
        z5 = self._write_zip(
            "guest_no_so.zip",
            {
                "panfrost_icd.aarch64.json": json.dumps(
                    {"ICD": {"library_path": "libvulkan_panfrost.so"}}
                ).encode("utf-8")
            },
        )
        r5 = verifier.verify_artifact(z5, "guest")
        self.assertFalse(r5.ok)
        self.assertTrue(any("libvulkan_panfrost.so" in e for e in r5.errors), r5.errors)

    def test_cli_exit_codes_and_json_output(self) -> None:
        so_ok = self._write_so("cli_ok.so", build_synthetic_elf64())
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = verifier.main(["--mode", "host", "--json", str(so_ok)])
        self.assertEqual(rc, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "host")

        so_bad = self._write_so(
            "cli_bad.so",
            build_synthetic_elf64(pt_load_aligns=[4096]),
        )
        out2 = io.StringIO()
        err2 = io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            rc2 = verifier.main(["--mode", "host", str(so_bad)])
        self.assertEqual(rc2, 1)
        self.assertIn("FAIL", out2.getvalue())

        out3 = io.StringIO()
        err3 = io.StringIO()
        with redirect_stdout(out3), redirect_stderr(err3):
            rc3 = verifier.main(["--mode", "host", str(self.tmp_path / "does_not_exist.so")])
        self.assertEqual(rc3, 2)


if __name__ == "__main__":
    unittest.main()
