#!/usr/bin/env python3
"""Unit tests for pkgs/usb-tools vendored sources, sync check, and catalog/updates-v1.json integrity."""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
USB_TOOLS_DIR = REPO_ROOT / "pkgs" / "usb-tools"
USB_TOOLS_SRC = USB_TOOLS_DIR / "src"

EXPECTED_SRC_FILES = (
    "Makefile",
    "jx_vusb_proto.h",
    "oronix-usb.c",
    "oronix-usb-serial.c",
    "oronix-usb-flash.c",
    "test_oronix_usb.c",
    "test_oronix_usb_serial.c",
    "test_oronix_usb_flash.c",
)

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class TestUsbToolsPackaging(unittest.TestCase):
    def test_vendored_sources_exact_file_set_and_proto_contract(self) -> None:
        self.assertTrue(USB_TOOLS_SRC.is_dir(), f"Missing {USB_TOOLS_SRC}")
        actual = sorted(p.name for p in USB_TOOLS_SRC.iterdir())
        self.assertEqual(actual, sorted(EXPECTED_SRC_FILES))
        for name in EXPECTED_SRC_FILES:
            path = USB_TOOLS_SRC / name
            self.assertTrue(path.is_file(), f"Missing vendored file: {path}")
            self.assertGreater(path.stat().st_size, 0, f"Empty vendored file: {path}")

        proto = (USB_TOOLS_SRC / "jx_vusb_proto.h").read_text(encoding="utf-8")
        self.assertIn("VUSB_CTL_MAGIC", proto)
        self.assertIn("VUSB_OP_SUBSCRIBE_UEVENT", proto)

    def test_default_nix_metadata_and_cross_safe_check(self) -> None:
        nix_text = (USB_TOOLS_DIR / "default.nix").read_text(encoding="utf-8")
        self.assertIn('pname = "oronix-usb-tools";', nix_text)
        self.assertIn('homepage = "https://github.com/Era-Nova/oronix-usbbridge";', nix_text)
        self.assertIn("license = lib.licenses.gpl3Plus;", nix_text)
        self.assertIn("platforms = lib.platforms.linux;", nix_text)
        self.assertIn("Era-Nova/oronix-usbbridge", nix_text)
        self.assertIn("canExecute", nix_text)
        for binary in ("oronix-usb", "oronix-usb-serial", "oronix-usb-flash"):
            self.assertIn(f'"$out/bin/{binary}"', nix_text)

    def test_optional_upstream_cli_byte_sync(self) -> None:
        upstream = os.environ.get("ORONIX_USBBRIDGE_DIR", "").strip()
        if not upstream:
            self.skipTest("ORONIX_USBBRIDGE_DIR not set")
        cli_dir = Path(upstream) / "cli"
        self.assertTrue(cli_dir.is_dir(), f"Missing upstream cli dir: {cli_dir}")
        for name in EXPECTED_SRC_FILES:
            vendored = (USB_TOOLS_SRC / name).read_bytes()
            expected = (cli_dir / name).read_bytes()
            self.assertEqual(
                vendored,
                expected,
                f"Vendored pkgs/usb-tools/src/{name} drifted from {cli_dir / name}",
            )


class TestUpdatesCatalogSchema(unittest.TestCase):
    def test_updates_v1_json_schema_and_published_urls(self) -> None:
        path = REPO_ROOT / "catalog" / "updates-v1.json"
        self.assertTrue(path.is_file(), f"Missing {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schemaVersion"), 1)
        packages = data.get("packages")
        self.assertIsInstance(packages, dict)
        self.assertGreater(len(packages), 0)

        for pkg_id, entry in packages.items():
            self.assertIsInstance(entry, dict)
            self.assertEqual(entry.get("id"), pkg_id)
            self.assertIsInstance(entry.get("packageName"), str)
            self.assertTrue(entry["packageName"].strip())
            self.assertIsInstance(entry.get("versionCode"), int)
            self.assertGreater(entry["versionCode"], 0)
            self.assertIsInstance(entry.get("versionName"), str)
            self.assertTrue(entry["versionName"].strip())
            self.assertRegex(str(entry.get("sha256", "")), HEX64_RE)
            self.assertIsInstance(entry.get("sizeBytes"), int)
            self.assertGreater(entry["sizeBytes"], 0)
            for url_key in ("apkUrl", "releaseUrl"):
                url = entry.get(url_key, "")
                self.assertIsInstance(url, str)
                self.assertTrue(url.startswith("https://"), f"{pkg_id}.{url_key} must use https://")
                self.assertNotIn("<", url)
            self.assertRegex(str(entry.get("date", "")), DATE_RE)
            summary = entry.get("summary")
            self.assertIsInstance(summary, dict)
            for lang in ("en", "zh-CN"):
                self.assertIsInstance(summary.get(lang), str)
                self.assertTrue(summary[lang].strip())


if __name__ == "__main__":
    unittest.main()
