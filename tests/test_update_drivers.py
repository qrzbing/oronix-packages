#!/usr/bin/env python3
"""Unit tests for scripts/update_drivers.py and live drivers/drivers.json validation."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import update_drivers as ud  # noqa: E402

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha(char: str) -> str:
    return char * 64


class TestClassifyTurnipAsset(unittest.TestCase):
    def test_standard_host_and_guest(self) -> None:
        tag = "v27.0.0-20261223-r2"
        self.assertEqual(
            ud.classify_turnip_asset(f"Turnip-{tag}.zip", tag),
            ("host", "Standard"),
        )
        self.assertEqual(
            ud.classify_turnip_asset(f"Turnip-{tag}-Linux.zip", tag),
            ("guest", "Standard"),
        )

    def test_known_variants_host_and_guest(self) -> None:
        tag = "v27.0.0-20261223-r2"
        cases = [
            ("A8xx", "A8xx"),
            ("Banners-AIO", "Banners-AIO"),
            ("8G2-OneUI", "8G2-OneUI"),
            ("710-720-Test", "710-720-Test"),
            ("a8xx", "A8xx"),
            ("8g2-oneui", "8G2-OneUI"),
        ]
        for suffix, expected in cases:
            with self.subTest(suffix=suffix):
                self.assertEqual(
                    ud.classify_turnip_asset(f"Turnip-{tag}-{suffix}.zip", tag),
                    ("host", expected),
                )
                self.assertEqual(
                    ud.classify_turnip_asset(f"Turnip-{tag}-{suffix}-Linux.zip", tag),
                    ("guest", expected),
                )

    def test_wayland_excluded_case_insensitive(self) -> None:
        tag = "v27.0.0-20261223-r2"
        self.assertIsNone(ud.classify_turnip_asset(f"Turnip-{tag}-Wayland.zip", tag))
        self.assertIsNone(ud.classify_turnip_asset(f"Turnip-{tag}-A8xx-Wayland.zip", tag))
        self.assertIsNone(ud.classify_turnip_asset(f"Turnip-{tag}-wayland.ZIP", tag))

    def test_non_turnip_and_non_zip_excluded(self) -> None:
        tag = "v27.0.0-20261223-r2"
        self.assertIsNone(ud.classify_turnip_asset("symbols-abc123.tsv.gz", tag))
        self.assertIsNone(ud.classify_turnip_asset("README.md", tag))
        self.assertIsNone(ud.classify_turnip_asset("Turnip-v27.tar.gz", tag))
        self.assertIsNone(ud.classify_turnip_asset("", tag))

    def test_future_variant_preserved(self) -> None:
        tag = "v28.0.0"
        self.assertEqual(
            ud.classify_turnip_asset("Turnip-v28.0.0-A9xx-Beta-Linux.zip", tag),
            ("guest", "A9xx-Beta"),
        )
        self.assertEqual(ud.variant_slug("A9xx-Beta"), "a9xx-beta")

    def test_slug_generation(self) -> None:
        self.assertEqual(ud.variant_slug("Standard"), "standard")
        self.assertEqual(ud.variant_slug("A8xx"), "a8xx")
        self.assertEqual(ud.variant_slug("Banners-AIO"), "banners-aio")
        self.assertEqual(ud.variant_slug("8G2-OneUI"), "8g2-oneui")
        self.assertEqual(ud.variant_slug("710-720-Test"), "710-720-test")


class TestSha256Normalization(unittest.TestCase):
    def test_valid_digests(self) -> None:
        h = "a1b2c3d4" * 8
        self.assertEqual(ud.normalize_sha256(f"sha256:{h}"), h)
        self.assertEqual(ud.normalize_sha256(f"  SHA256:{h.upper()}  "), h)
        self.assertEqual(ud.normalize_sha256(h), h)

    def test_invalid_digests(self) -> None:
        self.assertEqual(ud.normalize_sha256(None), "")
        self.assertEqual(ud.normalize_sha256(""), "")
        self.assertEqual(ud.normalize_sha256("sha256:short"), "")
        self.assertEqual(ud.normalize_sha256("g" * 64), "")


class TestBuildCatalogAndCli(unittest.TestCase):
    def _sample_releases(self) -> list[dict]:
        return [
            {
                "tag_name": "v99-draft",
                "draft": True,
                "published_at": "2026-12-24T00:00:00Z",
                "assets": [
                    {
                        "name": "Turnip-v99-draft-Linux.zip",
                        "browser_download_url": "https://example.invalid/draft.zip",
                        "digest": f"sha256:{_sha('f')}",
                        "size": 100,
                    }
                ],
            },
            {
                "tag_name": "v27.0.0-r2",
                "draft": False,
                "published_at": "2026-12-23T01:30:03Z",
                "assets": [
                    {
                        "name": "symbols-1234.tsv.gz",
                        "browser_download_url": "https://example.invalid/symbols.tsv.gz",
                        "digest": f"sha256:{_sha('0')}",
                        "size": 50,
                    },
                    {
                        "name": "Turnip-v27.0.0-r2-Wayland.zip",
                        "browser_download_url": "https://example.invalid/wl.zip",
                        "digest": f"sha256:{_sha('1')}",
                        "size": 111,
                    },
                    {
                        "name": "Turnip-v27.0.0-r2-A8xx-Linux.zip",
                        "browser_download_url": "https://example.invalid/a8-linux.zip",
                        "digest": f"sha256:{_sha('a')}",
                        "size": 2000,
                    },
                    {
                        "name": "Turnip-v27.0.0-r2-A8xx.zip",
                        "browser_download_url": "https://example.invalid/a8.zip",
                        "digest": f"sha256:{_sha('b')}",
                        "size": 1500,
                    },
                    {
                        "name": "Turnip-v27.0.0-r2-Linux.zip",
                        "browser_download_url": "https://example.invalid/std-linux.zip",
                        "digest": f"sha256:{_sha('c')}",
                        "size": 2100,
                    },
                    {
                        "name": "Turnip-v27.0.0-r2.zip",
                        "browser_download_url": "https://example.invalid/std.zip",
                        "digest": f"sha256:{_sha('d')}",
                        "size": 1600,
                    },
                ],
            },
            {
                "tag_name": "v27.0.0-r1",
                "draft": False,
                "published_at": "2026-12-22T01:00:00Z",
                "assets": [
                    {
                        "name": "Turnip-v27.0.0-r1-Banners-AIO-Linux.zip",
                        "browser_download_url": "https://example.invalid/aio-linux.zip",
                        "digest": f"sha256:{_sha('e')}",
                        "size": 3000,
                    },
                    {
                        "name": "Turnip-v27.0.0-r1-Banners-AIO.zip",
                        "browser_download_url": "https://example.invalid/aio.zip",
                        "digest": f"sha256:{_sha('9')}",
                        "size": 2500,
                    },
                    {
                        "name": "Turnip-v27.0.0-r1-Linux.zip",
                        "browser_download_url": "https://example.invalid/old-std-linux.zip",
                        "digest": f"sha256:{_sha('8')}",
                        "size": 2050,
                    },
                ],
            },
        ]

    def test_build_catalog_latest_and_releases(self) -> None:
        cat = ud.build_catalog(self._sample_releases(), download_fallback=False)
        self.assertEqual(cat["schemaVersion"], 1)
        self.assertEqual(cat["upstreamRepo"], ud.DEFAULT_UPSTREAM_REPO)
        self.assertEqual(cat["generatedAt"], "2026-12-23T01:30:03Z")

        # Draft skipped -> 2 releases remain.
        self.assertEqual([r["tag"] for r in cat["releases"]], ["v27.0.0-r2", "v27.0.0-r1"])
        # Variants inside release are sorted in canonical order (Standard before A8xx).
        self.assertEqual([a["variant"] for a in cat["releases"][0]["guest"]], ["Standard", "A8xx"])
        self.assertEqual([a["variant"] for a in cat["releases"][0]["host"]], ["Standard", "A8xx"])

        # Latest picks newest release per variant (Banners-AIO comes from r1!).
        self.assertEqual(cat["latest"]["Standard"]["tag"], "v27.0.0-r2")
        self.assertEqual(cat["latest"]["Standard"]["guest"]["sha256"], _sha("c"))
        self.assertEqual(cat["latest"]["Standard"]["host"]["sha256"], _sha("d"))
        self.assertEqual(cat["latest"]["A8xx"]["flakeAttr"], "turnip-a8xx")
        self.assertEqual(cat["latest"]["A8xx"]["openglDriverAttr"], "opengl-driver-turnip-a8xx")
        self.assertEqual(cat["latest"]["Banners-AIO"]["tag"], "v27.0.0-r1")
        self.assertEqual(cat["latest"]["Banners-AIO"]["guest"]["sha256"], _sha("e"))

    def test_cli_offline_roundtrip_and_check_stability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            inp = tmp_path / "releases.json"
            out = tmp_path / "drivers.json"
            inp.write_text(json.dumps(self._sample_releases()), encoding="utf-8")

            # --check fails before output exists
            self.assertEqual(
                ud.main(["--input-file", str(inp), "--output", str(out), "--check", "--no-download-fallback"]),
                1,
            )

            # Write output
            self.assertEqual(
                ud.main(["--input-file", str(inp), "--output", str(out), "--no-download-fallback"]),
                0,
            )
            first_bytes = out.read_text(encoding="utf-8")

            # --check passes with identical data
            self.assertEqual(
                ud.main(["--input-file", str(inp), "--output", str(out), "--check", "--no-download-fallback"]),
                0,
            )

            # Preserves existing generatedAt when data is unchanged
            parsed = json.loads(first_bytes)
            parsed["generatedAt"] = "2026-01-01T00:00:00Z"
            out.write_text(ud.format_catalog_json(parsed), encoding="utf-8")
            self.assertEqual(
                ud.main(["--input-file", str(inp), "--output", str(out), "--check", "--no-download-fallback"]),
                0,
            )


class TestLiveDriversJson(unittest.TestCase):
    def test_live_catalog_schema(self) -> None:
        catalog_path = REPO_ROOT / "drivers" / "drivers.json"
        self.assertTrue(catalog_path.is_file(), f"Missing {catalog_path}")
        data = json.loads(catalog_path.read_text(encoding="utf-8"))

        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(data["upstreamRepo"], ud.DEFAULT_UPSTREAM_REPO)
        self.assertTrue(data["generatedAt"].endswith("Z"))

        # Variants metadata check
        for variant in ud.KNOWN_VARIANT_ORDER:
            self.assertIn(variant, data["variants"])
            vm = data["variants"][variant]
            slug = ud.variant_slug(variant)
            self.assertEqual(vm["slug"], slug)
            self.assertEqual(vm["flakeAttr"], f"turnip-{slug}")
            self.assertEqual(vm["openglDriverAttr"], f"opengl-driver-turnip-{slug}")
            self.assertIsInstance(vm["fallbackOrder"], list)
            self.assertGreaterEqual(len(vm["fallbackOrder"]), 1)

        # Device rules check
        dr = data["deviceRules"]
        self.assertIn("adrenoRegex", dr)
        self.assertIn("adrenoRules", dr)
        self.assertIn("socRules", dr)
        self.assertTrue(any(r.get("variant") == "8G2-OneUI" and r.get("requireSamsung") and r.get("requireOneUi") for r in dr["adrenoRules"]))
        self.assertTrue(any(r.get("variant") == "8G2-OneUI" and "SM8550" in r.get("prefixes", []) for r in dr["socRules"]))

        # Releases & latest check
        self.assertGreaterEqual(len(data["releases"]), 1)
        self.assertLessEqual(len(data["releases"]), ud.DEFAULT_MAX_RELEASES)
        self.assertIn("Standard", data["latest"])

        for variant, entry in data["latest"].items():
            self.assertTrue(entry["tag"])
            self.assertRegex(entry["date"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertTrue(entry["flakeAttr"].startswith("turnip-"))
            self.assertTrue(entry["openglDriverAttr"].startswith("opengl-driver-turnip-"))
            for side in ("host", "guest"):
                asset = entry.get(side)
                if asset is None:
                    continue
                self.assertTrue(asset["url"].startswith("https://"))
                self.assertRegex(asset["sha256"], HEX64_RE)
                self.assertGreater(asset["size"], 0)
                self.assertNotIn("-wayland.zip", asset["name"].lower())
                if side == "guest":
                    self.assertTrue(asset["name"].lower().endswith("-linux.zip"))
                else:
                    self.assertFalse(asset["name"].lower().endswith("-linux.zip"))


if __name__ == "__main__":
    unittest.main()
