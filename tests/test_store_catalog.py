#!/usr/bin/env python3
"""Unit tests for store/index.json generator and static store catalog validation."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_catalog_flake as ccf  # noqa: E402
import generate_store_index as gsi  # noqa: E402


class TestGenerateStoreIndex(unittest.TestCase):
    def test_build_store_index_schema_and_platforms(self) -> None:
        sample = {
            "aarch64-linux": {
                "preset-starter": {
                    "pname": "oronix-preset-starter",
                    "version": "",
                    "description": "Starter preset",
                    "unfree": False,
                    "broken": False,
                },
                "box64-wine": {
                    "pname": "oronix-box64-wine",
                    "version": "",
                    "description": "ARM64 only",
                    "unfree": False,
                    "broken": False,
                },
            },
            "x86_64-linux": {
                "preset-starter": {
                    "pname": "oronix-preset-starter",
                    "version": "",
                    "description": "Starter preset",
                    "unfree": False,
                    "broken": False,
                },
            },
        }
        idx = gsi.build_store_index(sample)
        self.assertEqual(
            list(idx.keys()),
            [
                "packages.aarch64-linux.box64-wine",
                "packages.aarch64-linux.preset-starter",
                "packages.x86_64-linux.preset-starter",
            ],
        )
        self.assertEqual(
            idx["packages.aarch64-linux.preset-starter"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertEqual(
            idx["packages.aarch64-linux.box64-wine"]["meta"]["platforms"],
            ["aarch64-linux"],
        )
        self.assertEqual(
            idx["packages.aarch64-linux.preset-starter"]["description"],
            idx["packages.aarch64-linux.preset-starter"]["meta"]["description"],
        )


class TestLiveStoreAndTemplatesCatalogs(unittest.TestCase):
    def test_templates_has_starter_first_and_size_tiers(self) -> None:
        templates = json.loads((REPO_ROOT / "templates" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(templates["schemaVersion"], 1)
        presets = templates["presets"]
        self.assertGreaterEqual(len(presets), 10)
        self.assertEqual(presets[0]["id"], "starter-desktop")
        self.assertEqual(presets[0]["baseProfile"], "desktop")
        self.assertEqual(presets[0]["flakeAttr"], "preset-starter")
        self.assertEqual(presets[0]["sizeTier"], "light")
        by_id = {p["id"]: p for p in presets}
        self.assertIn("niri-desktop", by_id)
        niri_preset = by_id["niri-desktop"]
        self.assertEqual(niri_preset["baseProfile"], "desktop")
        self.assertEqual(niri_preset["sizeTier"], "light")
        self.assertEqual(niri_preset["flakeAttr"], "preset-niri")
        self.assertEqual(niri_preset["suggestedName"], "Niri Desktop")
        self.assertEqual(niri_preset["packages"], [{"sourceId": "oronix-packages", "attr": "preset-niri"}])
        self.assertEqual(niri_preset["instance"], {"zink": True})
        self.assertIn("cli-workspace", by_id)
        cli_preset = by_id["cli-workspace"]
        self.assertEqual(cli_preset["baseProfile"], "cli")
        self.assertEqual(cli_preset["sizeTier"], "light")
        self.assertEqual(cli_preset["flakeAttr"], "preset-cli")
        self.assertEqual(cli_preset["suggestedName"], "CLI")
        for preset in presets:
            self.assertIn(preset.get("baseProfile"), ccf.VALID_BASE_PROFILES)
            self.assertIn(preset.get("sizeTier"), ccf.VALID_SIZE_TIERS)
            for app in preset.get("customApps", []):
                self.assertNotIn("\n", app["exec"])
                self.assertNotIn("sh -c", app["exec"])
                self.assertNotIn("vkcube-wayland", app["exec"])

    def test_live_store_index_under_size_limit(self) -> None:
        path = REPO_ROOT / "store" / "index.json"
        self.assertTrue(path.is_file(), f"Missing {path}")
        raw = path.read_bytes()
        self.assertLess(len(raw), gsi.MAX_INDEX_BYTES)
        data = json.loads(raw.decode("utf-8"))
        self.assertIn("packages.aarch64-linux.doctor", data)
        self.assertIn("packages.x86_64-linux.doctor", data)
        self.assertEqual(data["packages.aarch64-linux.doctor"]["pname"], "oronix-doctor")
        self.assertEqual(data["packages.x86_64-linux.doctor"]["pname"], "oronix-doctor")
        self.assertEqual(
            data["packages.aarch64-linux.doctor"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertIn("packages.aarch64-linux.wm-niri", data)
        self.assertIn("packages.x86_64-linux.wm-niri", data)
        self.assertEqual(data["packages.aarch64-linux.wm-niri"]["pname"], "oronix-wm-niri")
        self.assertEqual(data["packages.x86_64-linux.wm-niri"]["pname"], "oronix-wm-niri")
        self.assertEqual(
            data["packages.aarch64-linux.wm-niri"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertIn("packages.aarch64-linux.usb-tools", data)
        self.assertIn("packages.x86_64-linux.usb-tools", data)
        self.assertEqual(data["packages.aarch64-linux.usb-tools"]["pname"], "oronix-usb-tools")
        self.assertEqual(data["packages.x86_64-linux.usb-tools"]["pname"], "oronix-usb-tools")
        usb_nix = (REPO_ROOT / "pkgs" / "usb-tools" / "default.nix").read_text(encoding="utf-8")
        usb_ver_match = re.search(r'^\s*version\s*=\s*"([^"]+)";', usb_nix, re.MULTILINE)
        self.assertIsNotNone(usb_ver_match, "Missing version in pkgs/usb-tools/default.nix")
        usb_ver = usb_ver_match.group(1)
        self.assertRegex(usb_ver, r"^\d+\.\d+\.\d+$")
        self.assertEqual(data["packages.aarch64-linux.usb-tools"]["version"], usb_ver)
        self.assertEqual(data["packages.x86_64-linux.usb-tools"]["version"], usb_ver)
        self.assertFalse(data["packages.aarch64-linux.usb-tools"]["meta"]["unfree"])
        self.assertEqual(
            data["packages.aarch64-linux.usb-tools"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertIn("packages.aarch64-linux.preset-niri", data)
        self.assertIn("packages.x86_64-linux.preset-niri", data)
        self.assertEqual(
            data["packages.aarch64-linux.preset-niri"]["pname"],
            "oronix-preset-niri",
        )
        self.assertEqual(
            data["packages.aarch64-linux.preset-niri"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertIn("packages.aarch64-linux.preset-starter", data)
        self.assertIn("packages.x86_64-linux.preset-starter", data)
        self.assertIn("packages.aarch64-linux.panvk-universal", data)
        self.assertIn("packages.aarch64-linux.opengl-driver-panvk-universal", data)
        self.assertNotIn("packages.x86_64-linux.panvk-universal", data)
        self.assertEqual(
            data["packages.aarch64-linux.panvk-universal"]["pname"],
            "panvk-oronix-universal",
        )
        self.assertEqual(
            data["packages.aarch64-linux.preset-starter"]["pname"],
            "oronix-preset-starter",
        )
        self.assertIn("packages.aarch64-linux.preset-cli", data)
        self.assertIn("packages.x86_64-linux.preset-cli", data)
        self.assertEqual(
            data["packages.aarch64-linux.preset-cli"]["pname"],
            "oronix-preset-cli",
        )
        self.assertEqual(
            data["packages.aarch64-linux.preset-cli"]["meta"]["platforms"],
            ["aarch64-linux", "x86_64-linux"],
        )
        self.assertFalse(any(".bases." in k for k in data))

    def test_live_featured_schema_and_recommended_rules(self) -> None:
        path = REPO_ROOT / "store" / "featured.json"
        self.assertTrue(path.is_file(), f"Missing {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual([c["id"] for c in data["categories"]], ccf.EXPECTED_FEATURED_CATEGORIES)

        recommended_attrs = {
            item["attr"] for item in data["items"] if "recommended" in item.get("categories", [])
        }
        self.assertNotIn("btop", recommended_attrs)
        self.assertNotIn("xfce.thunar", recommended_attrs)
        self.assertEqual(
            (data["items"][0]["sourceId"], data["items"][0]["attr"]),
            ("oronix-packages", "doctor"),
        )
        self.assertIn("doctor", recommended_attrs)
        self.assertIn("wm-niri", recommended_attrs)
        self.assertIn("kitty", recommended_attrs)
        self.assertIn("wpsoffice-365", recommended_attrs)
        self.assertIn("libreoffice", recommended_attrs)

        by_key = {(item["sourceId"], item["attr"]): item for item in data["items"]}
        self.assertEqual(len(by_key), len(data["items"]))
        doctor_item = by_key[("oronix-packages", "doctor")]
        self.assertEqual(doctor_item["pname"], "oronix-doctor")
        self.assertFalse(doctor_item["unfree"])
        self.assertEqual(doctor_item["systems"], ["aarch64-linux", "x86_64-linux"])
        self.assertIn("oronix", doctor_item["categories"])
        wm_item = by_key[("oronix-packages", "wm-niri")]
        self.assertEqual(wm_item["pname"], "oronix-wm-niri")
        self.assertFalse(wm_item["unfree"])
        self.assertEqual(wm_item["systems"], ["aarch64-linux", "x86_64-linux"])
        self.assertIn("oronix", wm_item["categories"])
        self.assertIn("recommended", wm_item["categories"])
        usb_item = by_key[("oronix-packages", "usb-tools")]
        self.assertEqual(usb_item["pname"], "oronix-usb-tools")
        self.assertFalse(usb_item["unfree"])
        self.assertEqual(usb_item["systems"], ["aarch64-linux", "x86_64-linux"])
        self.assertIn("oronix", usb_item["categories"])
        self.assertIn("tools", usb_item["categories"])
        preset_niri_item = by_key[("oronix-packages", "preset-niri")]
        self.assertEqual(preset_niri_item["pname"], "oronix-preset-niri")
        self.assertFalse(preset_niri_item["unfree"])
        self.assertEqual(preset_niri_item["systems"], ["aarch64-linux", "x86_64-linux"])
        self.assertIn("oronix", preset_niri_item["categories"])
        self.assertTrue(by_key[("qrzbing-nur-packages", "wpsoffice-365")]["unfree"])
        self.assertTrue(by_key[("nixos-unstable", "obsidian")]["unfree"])
        self.assertEqual(by_key[("oronix-packages", "preset-box64-wine")]["systems"], ["aarch64-linux"])
        self.assertEqual(by_key[("qrzbing-nur-packages", "qrzCustomized.fex")]["systems"], ["aarch64-linux"])
        self.assertEqual(by_key[("qrzbing-nur-packages", "opentrace")]["systems"], ["x86_64-linux"])


if __name__ == "__main__":
    unittest.main()
