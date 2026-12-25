#!/usr/bin/env python3
"""Verify built PanVK hotfix artifacts (.so or .zip) for Guest Linux or Host Android.

Pure Python 3 standard library implementation (zero third-party dependencies).
Designed to gate CI releases before publishing GitHub Release assets.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import struct
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
ET_DYN = 3
EM_AARCH64 = 183

PT_LOAD = 1

SHT_DYNAMIC = 6
SHT_DYNSYM = 11

DT_NULL = 0
DT_NEEDED = 1

SHN_UNDEF = 0
STB_GLOBAL = 1
STB_WEAK = 2
STV_DEFAULT = 0
STV_PROTECTED = 3

HOST_MIN_PT_LOAD_ALIGN = 16384  # 16 KiB Android 15-17 page alignment
HOST_MAX_MIN_API = 29

REQUIRED_EXPORT_SYMBOL = "vk_icdGetInstanceProcAddr"
REQUIRED_RODATA_MARKERS: tuple[bytes, ...] = (
    b"sync_file duplication failed: %m",
    b"PANVK_KBASE_DRI3",
)
FORBIDDEN_RODATA_MARKERS: tuple[bytes, ...] = (
    b"dup() failed: %m",
)

RODATA_CHUNK_SIZE = 65536


@dataclass
class SectionHeader:
    name: str
    sh_type: int
    sh_flags: int
    sh_addr: int
    sh_offset: int
    sh_size: int
    sh_link: int
    sh_info: int
    sh_addralign: int
    sh_entsize: int


@dataclass
class VerificationReport:
    path: str
    mode: str
    artifact_type: str
    ok: bool = True
    errors: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mode": self.mode,
            "artifactType": self.artifact_type,
            "ok": self.ok,
            "errors": self.errors,
            "details": self.details,
        }


def _read_exact(fp: BinaryIO, offset: int, size: int, label: str) -> bytes:
    if offset < 0 or size < 0:
        raise ValueError(f"Invalid bounds for {label}: offset={offset}, size={size}")
    fp.seek(offset)
    data = fp.read(size)
    if len(data) != size:
        raise ValueError(
            f"Truncated ELF while reading {label}: wanted {size} bytes at {offset}, got {len(data)}"
        )
    return data


def _read_cstr(blob: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(blob):
        return ""
    end = blob.find(b"\x00", offset)
    if end == -1:
        end = len(blob)
    return blob[offset:end].decode("utf-8", errors="replace")


def _scan_section_markers(
    fp: BinaryIO,
    sections: list[SectionHeader],
    file_size: int,
    needles: tuple[bytes, ...],
    chunk_size: int = RODATA_CHUNK_SIZE,
) -> dict[bytes, bool]:
    """Stream section bytes in fixed chunks with overlap to detect marker byte sequences."""
    found: dict[bytes, bool] = {n: False for n in needles}
    if not needles or not sections:
        return found

    max_len = max(len(n) for n in needles)
    overlap = max(0, max_len - 1)
    effective_chunk = max(chunk_size, max_len)

    for sec in sections:
        if sec.sh_offset + sec.sh_size > file_size:
            raise ValueError(
                f"Section {sec.name!r} extends past EOF "
                f"(offset={sec.sh_offset}, size={sec.sh_size}, file_size={file_size})"
            )
        remaining = sec.sh_size
        fp.seek(sec.sh_offset)
        tail = b""
        while remaining > 0:
            to_read = min(effective_chunk, remaining)
            chunk = fp.read(to_read)
            if not chunk:
                break
            remaining -= len(chunk)
            window = tail + chunk
            for needle in needles:
                if not found[needle] and needle in window:
                    found[needle] = True
            if all(found.values()):
                return found
            tail = window[-overlap:] if overlap > 0 else b""

    return found


def verify_elf_file(
    so_path: Path,
    mode: str,
    report: VerificationReport,
    *,
    rodata_chunk_size: int = RODATA_CHUNK_SIZE,
) -> None:
    """Validate an ELF64 shared object against Guest (glibc) or Host (Android Bionic) gates."""
    try:
        file_size = so_path.stat().st_size
    except OSError as exc:
        report.fail(f"Cannot stat ELF file {so_path}: {exc}")
        return

    if file_size < 64:
        report.fail(f"File too small to be ELF64 ({file_size} bytes)")
        return

    with so_path.open("rb") as fp:
        try:
            ehdr = _read_exact(fp, 0, 64, "ELF64 header")
        except ValueError as exc:
            report.fail(str(exc))
            return

        if ehdr[:4] != ELF_MAGIC:
            report.fail(f"Not an ELF file (magic={ehdr[:4]!r})")
            return

        ei_class = ehdr[4]
        ei_data = ehdr[5]
        if ei_class != ELFCLASS64:
            report.fail(f"Expected ELFCLASS64 (2), got {ei_class}")
            return
        if ei_data != ELFDATA2LSB:
            report.fail(f"Expected little-endian ELFDATA2LSB (1), got {ei_data}")
            return

        (
            e_type,
            e_machine,
            _e_version,
            _e_entry,
            e_phoff,
            e_shoff,
            _e_flags,
            _e_ehsize,
            e_phentsize,
            e_phnum,
            e_shentsize,
            e_shnum,
            e_shstrndx,
        ) = struct.unpack("<HHIQQQIHHHHHH", ehdr[16:64])

        report.details["elf"] = {
            "e_type": e_type,
            "e_machine": e_machine,
            "e_phnum": e_phnum,
            "e_shnum": e_shnum,
        }

        if e_type != ET_DYN:
            report.fail(f"Expected ET_DYN ({ET_DYN}), got e_type={e_type}")
        if e_machine != EM_AARCH64:
            report.fail(f"Expected EM_AARCH64 ({EM_AARCH64}), got e_machine={e_machine}")

        # 1. Program headers (PT_LOAD alignment check)
        pt_load_aligns: list[int] = []
        if e_phnum == 0 or e_phoff == 0:
            report.fail("ELF has no program headers (missing PT_LOAD segments)")
        elif e_phentsize < 56:
            report.fail(f"Invalid ELF64 program header entry size: {e_phentsize}")
        elif e_phoff + e_phnum * e_phentsize > file_size:
            report.fail("Program header table extends past EOF")
        else:
            ph_table = _read_exact(fp, e_phoff, e_phnum * e_phentsize, "program headers")
            for idx in range(e_phnum):
                base = idx * e_phentsize
                p_type, _p_flags, _p_offset, _p_vaddr, _p_paddr, _p_filesz, _p_memsz, p_align = (
                    struct.unpack("<IIQQQQQQ", ph_table[base : base + 56])
                )
                if p_type == PT_LOAD:
                    pt_load_aligns.append(p_align)
            report.details["ptLoadAlignments"] = pt_load_aligns
            if not pt_load_aligns:
                report.fail("ELF contains no PT_LOAD segments")
            elif mode == "host":
                bad_aligns = [
                    (i, a) for i, a in enumerate(pt_load_aligns) if a < HOST_MIN_PT_LOAD_ALIGN
                ]
                if bad_aligns:
                    formatted = ", ".join(f"PT_LOAD[{i}]=0x{a:x} ({a})" for i, a in bad_aligns)
                    report.fail(
                        f"Host Android binary requires all PT_LOAD p_align >= {HOST_MIN_PT_LOAD_ALIGN} "
                        f"(16 KiB page alignment); found {formatted}"
                    )

        # 2. Section headers
        if e_shnum == 0 or e_shoff == 0:
            report.fail("ELF has no section headers (.dynamic/.dynsym/.rodata cannot be verified)")
            return
        if e_shentsize < 64:
            report.fail(f"Invalid ELF64 section header entry size: {e_shentsize}")
            return
        if e_shoff + e_shnum * e_shentsize > file_size:
            report.fail("Section header table extends past EOF")
            return

        sh_table = _read_exact(fp, e_shoff, e_shnum * e_shentsize, "section headers")
        raw_sections: list[tuple[int, int, int, int, int, int, int, int, int, int]] = []
        for idx in range(e_shnum):
            base = idx * e_shentsize
            raw_sections.append(struct.unpack("<IIQQQQIIQQ", sh_table[base : base + 64]))

        if e_shstrndx >= len(raw_sections):
            report.fail(f"Invalid e_shstrndx={e_shstrndx} (e_shnum={e_shnum})")
            return

        shstr_off = raw_sections[e_shstrndx][4]
        shstr_size = raw_sections[e_shstrndx][5]
        if shstr_off + shstr_size > file_size:
            report.fail(".shstrtab extends past EOF")
            return
        shstrtab = _read_exact(fp, shstr_off, shstr_size, ".shstrtab")

        sections: list[SectionHeader] = []
        for entry in raw_sections:
            name = _read_cstr(shstrtab, entry[0])
            sections.append(
                SectionHeader(
                    name=name,
                    sh_type=entry[1],
                    sh_flags=entry[2],
                    sh_addr=entry[3],
                    sh_offset=entry[4],
                    sh_size=entry[5],
                    sh_link=entry[6],
                    sh_info=entry[7],
                    sh_addralign=entry[8],
                    sh_entsize=entry[9],
                )
            )

        sections_by_name = {sec.name: sec for sec in sections}

        # 3. Parse .dynamic / DT_NEEDED
        dyn_sec = next((s for s in sections if s.sh_type == SHT_DYNAMIC), None) or sections_by_name.get(
            ".dynamic"
        )
        if dyn_sec is None:
            report.fail("Missing .dynamic section")
        else:
            dynstr_sec = (
                sections[dyn_sec.sh_link]
                if 0 < dyn_sec.sh_link < len(sections)
                else sections_by_name.get(".dynstr")
            )
            if dynstr_sec is None:
                report.fail("Missing .dynstr section linked from .dynamic")
            else:
                try:
                    dyn_bytes = _read_exact(fp, dyn_sec.sh_offset, dyn_sec.sh_size, ".dynamic")
                    dynstr_bytes = _read_exact(
                        fp, dynstr_sec.sh_offset, dynstr_sec.sh_size, ".dynstr"
                    )
                except ValueError as exc:
                    report.fail(str(exc))
                else:
                    dt_needed: list[str] = []
                    entsize = dyn_sec.sh_entsize if dyn_sec.sh_entsize >= 16 else 16
                    for off in range(0, len(dyn_bytes) - 15, entsize):
                        d_tag, d_val = struct.unpack("<qQ", dyn_bytes[off : off + 16])
                        if d_tag == DT_NULL:
                            break
                        if d_tag == DT_NEEDED:
                            lib = _read_cstr(dynstr_bytes, d_val)
                            if lib:
                                dt_needed.append(lib)

                    report.details["dtNeeded"] = dt_needed
                    needed_set = set(dt_needed)

                    if mode == "host":
                        if "libc.so" not in needed_set:
                            report.fail(
                                f"Host Android binary missing Bionic libc.so in DT_NEEDED (found: {dt_needed})"
                            )
                        if "libc.so.6" in needed_set:
                            report.fail(
                                f"Host Android binary must not depend on glibc libc.so.6 (found: {dt_needed})"
                            )
                        x11_deps = [lib for lib in dt_needed if lib.lower().startswith("libx11")]
                        if x11_deps:
                            report.fail(
                                f"Host Android binary must not directly link X11 ({x11_deps}); X11 must be dlopened"
                            )
                    elif mode == "guest":
                        if "libc.so.6" not in needed_set:
                            report.fail(
                                f"Guest Linux glibc binary missing libc.so.6 in DT_NEEDED (found: {dt_needed})"
                            )
                        if "libc.so" in needed_set:
                            report.fail(
                                f"Guest Linux glibc binary must not depend on Bionic libc.so (found: {dt_needed})"
                            )

        # 4. Parse .dynsym / .dynstr for exported vk_icdGetInstanceProcAddr
        dynsym_sec = next((s for s in sections if s.sh_type == SHT_DYNSYM), None) or sections_by_name.get(
            ".dynsym"
        )
        if dynsym_sec is None:
            report.fail("Missing .dynsym section")
        else:
            symstr_sec = (
                sections[dynsym_sec.sh_link]
                if 0 < dynsym_sec.sh_link < len(sections)
                else sections_by_name.get(".dynstr")
            )
            if symstr_sec is None:
                report.fail("Missing .dynstr section linked from .dynsym")
            else:
                try:
                    dynsym_bytes = _read_exact(
                        fp, dynsym_sec.sh_offset, dynsym_sec.sh_size, ".dynsym"
                    )
                    symstr_bytes = _read_exact(
                        fp, symstr_sec.sh_offset, symstr_sec.sh_size, ".dynstr"
                    )
                except ValueError as exc:
                    report.fail(str(exc))
                else:
                    exported_target = False
                    entsize = dynsym_sec.sh_entsize if dynsym_sec.sh_entsize >= 24 else 24
                    for off in range(0, len(dynsym_bytes) - 23, entsize):
                        st_name, st_info, st_other, st_shndx, _st_val, _st_size = struct.unpack(
                            "<IBBHQQ", dynsym_bytes[off : off + 24]
                        )
                        if st_shndx == SHN_UNDEF:
                            continue
                        st_bind = st_info >> 4
                        st_vis = st_other & 0x3
                        if st_bind not in (STB_GLOBAL, STB_WEAK):
                            continue
                        if st_vis not in (STV_DEFAULT, STV_PROTECTED):
                            continue
                        sym_name = _read_cstr(symstr_bytes, st_name)
                        if sym_name == REQUIRED_EXPORT_SYMBOL:
                            exported_target = True
                            break

                    report.details["exportedVkIcdGetInstanceProcAddr"] = exported_target
                    if not exported_target:
                        report.fail(
                            f"Missing exported dynamic symbol {REQUIRED_EXPORT_SYMBOL!r} in .dynsym"
                        )

        # 5. Streaming scan of .rodata (and .rodata.*) for PR #66 and kbase markers
        rodata_sections = [
            s for s in sections if s.name == ".rodata" or s.name.startswith(".rodata.")
        ]
        if not rodata_sections:
            report.fail("Missing .rodata section")
        else:
            all_markers = REQUIRED_RODATA_MARKERS + FORBIDDEN_RODATA_MARKERS
            try:
                found = _scan_section_markers(
                    fp,
                    rodata_sections,
                    file_size,
                    all_markers,
                    chunk_size=rodata_chunk_size,
                )
            except ValueError as exc:
                report.fail(str(exc))
            else:
                report.details["rodataMarkers"] = {
                    m.decode("ascii"): found[m] for m in all_markers
                }
                for req in REQUIRED_RODATA_MARKERS:
                    if not found[req]:
                        report.fail(
                            f"Missing required .rodata marker: {req.decode('ascii')!r}"
                        )
                for forb in FORBIDDEN_RODATA_MARKERS:
                    if found[forb]:
                        report.fail(
                            f"Found forbidden .rodata marker (unpatched FD leak code?): "
                            f"{forb.decode('ascii')!r}"
                        )


def _find_zip_member(
    infos: list[zipfile.ZipInfo],
    *,
    exact_name: str | None = None,
    basename_pattern: str | None = None,
    require_root: bool = False,
) -> zipfile.ZipInfo | None:
    for info in infos:
        if info.is_dir():
            continue
        posix = PurePosixPath(info.filename)
        if exact_name is not None:
            if require_root:
                if info.filename == exact_name:
                    return info
            elif posix.name == exact_name:
                return info
        elif basename_pattern is not None:
            if require_root and len(posix.parts) != 1:
                continue
            if fnmatch.fnmatch(posix.name, basename_pattern):
                return info
    return None


def verify_zip_artifact(
    zip_path: Path,
    mode: str,
    report: VerificationReport,
    *,
    rodata_chunk_size: int = RODATA_CHUNK_SIZE,
) -> None:
    """Validate zip packaging layout, metadata, and embedded libvulkan_panfrost.so."""
    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        report.fail(f"Failed to open zip archive {zip_path}: {exc}")
        return

    with zf:
        infos = zf.infolist()
        file_names = sorted(i.filename for i in infos if not i.is_dir())
        report.details["zipEntries"] = file_names

        require_root = mode == "host"
        so_info = _find_zip_member(
            infos, exact_name="libvulkan_panfrost.so", require_root=require_root
        )
        if so_info is None:
            loc = "at archive root" if require_root else "in archive"
            report.fail(f"Missing libvulkan_panfrost.so {loc}")

        if mode == "guest":
            icd_info = _find_zip_member(infos, basename_pattern="panfrost_icd*.json")
            if icd_info is None:
                report.fail("Guest zip missing panfrost_icd*.json manifest")
            else:
                report.details["icdEntry"] = icd_info.filename
                try:
                    icd_doc = json.loads(zf.read(icd_info).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    report.fail(f"Invalid JSON in {icd_info.filename}: {exc}")
                else:
                    if not isinstance(icd_doc, dict) or not isinstance(icd_doc.get("ICD"), dict):
                        report.fail(f"{icd_info.filename} missing top-level 'ICD' object")
                    elif not icd_doc["ICD"].get("library_path"):
                        report.fail(f"{icd_info.filename} missing 'ICD.library_path'")
        elif mode == "host":
            meta_info = _find_zip_member(infos, exact_name="meta.json", require_root=True)
            if meta_info is None:
                report.fail("Host Android adrenotools zip missing root meta.json")
            else:
                try:
                    meta_doc = json.loads(zf.read(meta_info).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    report.fail(f"Invalid JSON in meta.json: {exc}")
                else:
                    report.details["metaJson"] = meta_doc
                    if not isinstance(meta_doc, dict):
                        report.fail("meta.json must contain a JSON object")
                    else:
                        lib_name = meta_doc.get("libraryName")
                        if lib_name != "libvulkan_panfrost.so":
                            report.fail(
                                f"meta.json libraryName must be 'libvulkan_panfrost.so', got {lib_name!r}"
                            )
                        min_api = meta_doc.get("minApi")
                        if isinstance(min_api, bool) or not isinstance(min_api, int):
                            report.fail(
                                f"meta.json minApi must be an integer <= {HOST_MAX_MIN_API}, got {min_api!r}"
                            )
                        elif min_api < 1 or min_api > HOST_MAX_MIN_API:
                            report.fail(
                                f"meta.json minApi must be in 1..{HOST_MAX_MIN_API}, got {min_api}"
                            )

        if so_info is not None:
            with tempfile.TemporaryDirectory(prefix="panvk-verify-") as tmpdir:
                extracted_so = Path(tmpdir) / "libvulkan_panfrost.so"
                with zf.open(so_info, "r") as src, extracted_so.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=RODATA_CHUNK_SIZE)
                verify_elf_file(
                    extracted_so,
                    mode,
                    report,
                    rodata_chunk_size=rodata_chunk_size,
                )


def verify_artifact(
    path: str | os.PathLike[str],
    mode: str,
    *,
    rodata_chunk_size: int = RODATA_CHUNK_SIZE,
) -> VerificationReport:
    """Verify either a `.zip` package or raw `.so` binary for the given mode."""
    if mode not in ("guest", "host"):
        raise ValueError(f"Unsupported mode: {mode!r} (expected 'guest' or 'host')")

    artifact_path = Path(path)
    is_zip = artifact_path.suffix.lower() == ".zip" or (
        artifact_path.is_file() and zipfile.is_zipfile(artifact_path)
    )
    report = VerificationReport(
        path=str(artifact_path),
        mode=mode,
        artifact_type="zip" if is_zip else "so",
    )

    if not artifact_path.is_file():
        report.fail(f"Artifact does not exist or is not a file: {artifact_path}")
        return report

    if is_zip:
        verify_zip_artifact(
            artifact_path, mode, report, rodata_chunk_size=rodata_chunk_size
        )
    else:
        verify_elf_file(
            artifact_path, mode, report, rodata_chunk_size=rodata_chunk_size
        )
    return report


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify PanVK hotfix .so or .zip artifact (ELF64, PT_LOAD, DT_NEEDED, symbols, PR #66 markers)."
    )
    parser.add_argument(
        "--mode",
        required=True,
        choices=("guest", "host"),
        help="Target runtime ABI: 'guest' (Linux glibc aarch64) or 'host' (Android Bionic aarch64, 16 KiB aligned).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit verification report as JSON.",
    )
    parser.add_argument(
        "artifact",
        help="Path to libvulkan_panfrost.so or packaged .zip archive.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    artifact_path = Path(args.artifact)
    if not artifact_path.exists():
        print(f"ERROR: artifact not found: {artifact_path}", file=sys.stderr)
        return 2

    report = verify_artifact(artifact_path, args.mode)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        status = "PASS" if report.ok else "FAIL"
        print(f"[{status}] PanVK artifact check ({report.mode}, {report.artifact_type}): {report.path}")
        if "ptLoadAlignments" in report.details:
            aligns = ", ".join(f"0x{a:x}" for a in report.details["ptLoadAlignments"])
            print(f"  PT_LOAD alignments: {aligns}")
        if "dtNeeded" in report.details:
            print(f"  DT_NEEDED: {', '.join(report.details['dtNeeded'])}")
        if "exportedVkIcdGetInstanceProcAddr" in report.details:
            print(
                f"  vk_icdGetInstanceProcAddr exported: "
                f"{report.details['exportedVkIcdGetInstanceProcAddr']}"
            )
        if "rodataMarkers" in report.details:
            markers = ", ".join(
                f"{k}={'yes' if v else 'no'}"
                for k, v in report.details["rodataMarkers"].items()
            )
            print(f"  .rodata markers: {markers}")
        for err in report.errors:
            print(f"  ERROR: {err}", file=sys.stderr)

    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
