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


class TestClassifyPanvkAsset(unittest.TestCase):
    def test_accepts_adrenotools_and_emulator(self) -> None:
        tag = "panvk-kbase-v26.3.1"
        self.assertEqual(
            ud.classify_panvk_asset("Mesa-PanVK-Android-v26.3.1-795ca7ff-adrenotools.zip", tag),
            ("host", "PanVK-Universal"),
        )
        self.assertEqual(
            ud.classify_panvk_asset("Mesa-PanVK-v26.3.1-795ca7ff-EMULATOR.zip", tag),
            ("guest", "PanVK-Universal"),
        )

    def test_excludes_wrappers_and_non_zips(self) -> None:
        tag = "panvk-kbase-v26.3.1"
        excluded = [
            "Mesa-PanVK-Android-v26.3.1-795ca7ff-gamehub.zip",
            "Mesa-PanVK-Android-v26.3.1-795ca7ff-winlator.zip",
            "Mesa-PanVK-Android-v26.3.1-795ca7ff-bannerlator.zip",
            "Mesa-PanVK-Android-v26.3.1-795ca7ff-cmod.zip",
            "Mesa-PanVK-Android-v26.3.1-795ca7ff-ludashi.zip",
            "Mesa-PanVK-Android-v26.3.1-795ca7ff.adpkg.zip",
            "libvulkan_panfrost-android-aarch64.so",
            "libvulkan_panfrost-glibc-aarch64.so",
            "panfrost_icd.aarch64.json",
            "SHA256SUMS",
            "panplay.png",
            "",
        ]
        for name in excluded:
            with self.subTest(name=name):
                self.assertIsNone(ud.classify_panvk_asset(name, tag))


class TestMultiFamilyCatalog(unittest.TestCase):
    def _sample_panvk_releases(self) -> list[dict]:
        return [
            {
                "tag_name": "panvk-kbase-v99-draft",
                "draft": True,
                "prerelease": False,
                "published_at": "2026-12-05T00:00:00Z",
                "assets": [
                    {
                        "name": "Mesa-PanVK-v99-draft-EMULATOR.zip",
                        "browser_download_url": "https://example.invalid/draft-emu.zip",
                        "digest": f"sha256:{_sha('f')}",
                        "size": 1000,
                    }
                ],
            },
            {
                "tag_name": "panvk-kbase-v26.4.0-rc1",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-01T00:00:00Z",
                "assets": [
                    {
                        "name": "Mesa-PanVK-Android-v26.4.0-rc1-adrenotools.zip",
                        "browser_download_url": "https://example.invalid/rc-host.zip",
                        "digest": f"sha256:{_sha('1')}",
                        "size": 9000,
                    },
                    {
                        "name": "Mesa-PanVK-v26.4.0-rc1-EMULATOR.zip",
                        "browser_download_url": "https://example.invalid/rc-guest.zip",
                        "digest": f"sha256:{_sha('2')}",
                        "size": 8500,
                    },
                ],
            },
            {
                "tag_name": "panvk-kbase-v26.3.2-lowmem",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-11-15T00:00:00Z",
                "assets": [
                    {
                        "name": "Mesa-PanVK-v26.3.2-lowmem-EMULATOR.zip",
                        "browser_download_url": "https://example.invalid/lowmem.zip",
                        "digest": f"sha256:{_sha('3')}",
                        "size": 7000,
                    }
                ],
            },
            {
                "tag_name": "panvk-kbase-v26.3.1",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-10-31T07:28:55Z",
                "assets": [
                    {
                        "name": "Mesa-PanVK-Android-v26.3.1-795ca7ff-gamehub.zip",
                        "browser_download_url": "https://example.invalid/gamehub.zip",
                        "digest": f"sha256:{_sha('4')}",
                        "size": 9482332,
                    },
                    {
                        "name": "Mesa-PanVK-Android-v26.3.1-795ca7ff-winlator.zip",
                        "browser_download_url": "https://example.invalid/winlator.zip",
                        "digest": f"sha256:{_sha('5')}",
                        "size": 9482302,
                    },
                    {
                        "name": "Mesa-PanVK-Android-v26.3.1-795ca7ff-adrenotools.zip",
                        "browser_download_url": "https://example.invalid/adrenotools.zip",
                        "digest": f"sha256:{_sha('6')}",
                        "size": 9482291,
                    },
                    {
                        "name": "Mesa-PanVK-v26.3.1-795ca7ff-EMULATOR.zip",
                        "browser_download_url": "https://example.invalid/emulator.zip",
                        "digest": f"sha256:{_sha('7')}",
                        "size": 9126227,
                    },
                ],
            },
        ]

    def test_prerelease_and_wrappers_filtered_and_turnip_pure(self) -> None:
        turnip_rels = TestBuildCatalogAndCli()._sample_releases()
        cat = ud.build_catalog(
            turnip_rels,
            panvk_releases=self._sample_panvk_releases(),
            download_fallback=False,
        )
        # Legacy top-level Turnip fields stay pure and unpolluted.
        self.assertEqual(cat["schemaVersion"], 1)
        self.assertEqual(cat["catalogRevision"], 2)
        self.assertEqual(cat["upstreamRepo"], ud.DEFAULT_UPSTREAM_REPO)
        self.assertNotIn("PanVK-Universal", cat["variants"])
        self.assertNotIn("PanVK-Universal", cat["latest"])

        panvk = cat["families"]["panvk"]
        self.assertEqual(panvk["upstreamRepo"], ud.DEFAULT_PANVK_REPO)
        self.assertEqual(panvk["libPrefix"], "libvulkan_panfrost")
        self.assertEqual(panvk["icdFileName"], "panfrost_icd.aarch64.json")
        self.assertEqual(panvk["kernelDevice"], "/dev/mali0")
        # Draft, prerelease (rc1), and -lowmem are filtered out -> only stable v26.3.1 remains.
        self.assertEqual([r["tag"] for r in panvk["releases"]], ["panvk-kbase-v26.3.1"])
        self.assertFalse(panvk["releases"][0]["prerelease"])
        self.assertEqual(len(panvk["releases"][0]["host"]), 1)
        self.assertEqual(len(panvk["releases"][0]["guest"]), 1)

        latest = panvk["latest"]["PanVK-Universal"]
        self.assertEqual(latest["tag"], "panvk-kbase-v26.3.1")
        self.assertEqual(latest["flakeAttr"], "panvk-universal")
        self.assertEqual(latest["openglDriverAttr"], "opengl-driver-panvk-universal")
        self.assertEqual(latest["host"]["sha256"], _sha("6"))
        self.assertEqual(latest["guest"]["sha256"], _sha("7"))

    def test_cli_offline_roundtrip_with_panvk_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            t_in = tmp_path / "turnip.json"
            p_in = tmp_path / "panvk.json"
            out = tmp_path / "drivers.json"
            t_in.write_text(json.dumps(TestBuildCatalogAndCli()._sample_releases()), encoding="utf-8")
            p_in.write_text(json.dumps(self._sample_panvk_releases()), encoding="utf-8")

            argv = [
                "--input-file", str(t_in),
                "--panvk-input-file", str(p_in),
                "--output", str(out),
                "--no-download-fallback",
            ]
            self.assertEqual(ud.main(argv), 0)
            self.assertEqual(ud.main(argv + ["--check"]), 0)
            parsed = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(parsed["families"]["panvk"]["latest"]["PanVK-Universal"]["tag"], "panvk-kbase-v26.3.1")


class TestDeviceRulesMatching(unittest.TestCase):
    def _match_unsupported(self, renderer: str = "", soc: str = "") -> str | None:
        r_low = renderer.lower()
        s_up = soc.upper()
        for rule in ud.DEVICE_RULES["unsupportedRules"]:
            rx = rule.get("rendererRegex", "")
            if r_low and rx and re.search(rx, r_low, re.IGNORECASE):
                return rule["id"]
        if not r_low and s_up:
            for rule in ud.DEVICE_RULES["unsupportedRules"]:
                if any(s_up.startswith(p.upper()) for p in rule.get("socPrefixes", [])):
                    return rule["id"]
        return None

    def _match_family(self, renderer: str = "", soc: str = "") -> str | None:
        r_low = renderer.lower()
        s_up = soc.upper()
        for rule in ud.DEVICE_RULES["familyRules"]:
            rx = rule.get("rendererRegex", "")
            if r_low and rx and re.search(rx, r_low, re.IGNORECASE):
                return rule["family"]
        if not r_low and s_up:
            for rule in ud.DEVICE_RULES["familyRules"]:
                if any(s_up.startswith(p.upper()) for p in rule.get("socPrefixes", [])):
                    return rule["family"]
        return None

    def test_unsupported_gpus_blocked(self) -> None:
        cases = [
            ("Mali-G2-Ultra", "", "mali-v15"),
            ("ANGLE (ARM, Mali-G2-Ultra, OpenGL ES 3.2)", "", "mali-v15"),
            ("", "XRING O3", "mali-v15"),
            ("Mali-T880", "", "mali-legacy"),
            ("Mali-450 MP", "", "mali-legacy"),
            ("PowerVR Rogue GE8320", "", "powervr"),
            ("IMG DXT-48-1536", "", "powervr"),
            ("", "Tensor G5", "powervr"),
            ("Samsung Xclipse 940", "", "xclipse"),
            ("", "S5E9945", "xclipse"),
            ("Maleoon 910", "", "maleoon"),
            ("", "KIRIN9000S", "maleoon"),
            ("", "KIRIN9010", "maleoon"),
            ("", "KIRIN9020", "maleoon"),
            ("Adreno (TM) 540", "", "adreno-legacy"),
            ("SwiftShader", "", "software"),
        ]
        for renderer, soc, expected in cases:
            with self.subTest(renderer=renderer, soc=soc):
                self.assertEqual(self._match_unsupported(renderer, soc), expected)

    def test_kirin9000_not_misclassified_as_maleoon(self) -> None:
        self.assertIsNone(self._match_unsupported("", "KIRIN9000"))
        self.assertIsNone(self._match_unsupported("Mali-G78 MP24", "KIRIN9000"))
        self.assertEqual(self._match_family("Mali-G78 MP24", "KIRIN9000"), "panvk")

    def test_supported_mali_v6_to_v14_and_socs_hit_panvk(self) -> None:
        renderers = [
            "Mali-G71",
            "Mali-G52 MC2",
            "Mali-G57 MC3",
            "Mali-G78 MP24",
            "Mali-G610 MC6",
            "Immortalis-G715s MC11",
            "Immortalis-G720 MC12",
            "Immortalis-G925",
            "ANGLE (ARM, Immortalis-G925, OpenGL ES 3.2)",
            "Mali-G1-Ultra MC12",
            "Mali-G1-Premium",
            "Mali-G1-Pro",
        ]
        for renderer in renderers:
            with self.subTest(renderer=renderer):
                self.assertIsNone(self._match_unsupported(renderer=renderer))
                self.assertEqual(self._match_family(renderer=renderer), "panvk")

        for soc in ("MT6993", "MT6991", "MT6989", "MT6897", "XRING O1", "Tensor G4"):
            with self.subTest(soc=soc):
                self.assertIsNone(self._match_unsupported(soc=soc))
                self.assertEqual(self._match_family(soc=soc), "panvk")

    def test_adreno_not_caught_by_panvk_or_unsupported(self) -> None:
        for renderer in ("Adreno (TM) 740", "Adreno (TM) 830", "Adreno (TM) 650"):
            with self.subTest(renderer=renderer):
                self.assertIsNone(self._match_unsupported(renderer=renderer))
                self.assertIsNone(self._match_family(renderer=renderer))


class TestLiveDriversJson(unittest.TestCase):
    def test_live_catalog_schema(self) -> None:
        catalog_path = REPO_ROOT / "drivers" / "drivers.json"
        self.assertTrue(catalog_path.is_file(), f"Missing {catalog_path}")
        data = json.loads(catalog_path.read_text(encoding="utf-8"))

        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(data["catalogRevision"], 2)
        self.assertEqual(data["upstreamRepo"], ud.DEFAULT_UPSTREAM_REPO)
        self.assertTrue(data["generatedAt"].endswith("Z"))

        # Variants metadata check (legacy top-level Turnip purity preserved)
        self.assertNotIn("PanVK-Universal", data["variants"])
        self.assertNotIn("PanVK-Universal", data["latest"])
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
        self.assertIn("unsupportedRules", dr)
        self.assertIn("familyRules", dr)
        self.assertTrue(any(r.get("variant") == "8G2-OneUI" and r.get("requireSamsung") and r.get("requireOneUi") for r in dr["adrenoRules"]))
        self.assertTrue(any(r.get("variant") == "8G2-OneUI" and "SM8550" in r.get("prefixes", []) for r in dr["socRules"]))
        unsupported_ids = {r.get("id") for r in dr["unsupportedRules"]}
        self.assertTrue({"mali-v15", "mali-legacy", "powervr", "xclipse", "maleoon"}.issubset(unsupported_ids))
        self.assertTrue(any(r.get("family") == "panvk" and r.get("variant") == "PanVK-Universal" for r in dr["familyRules"]))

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

        # PanVK family live catalog check
        self.assertIn("panvk", data.get("families", {}))
        panvk = data["families"]["panvk"]
        self.assertEqual(panvk["upstreamRepo"], ud.DEFAULT_PANVK_REPO)
        self.assertEqual(panvk["libPrefix"], "libvulkan_panfrost")
        self.assertEqual(panvk["icdFileName"], "panfrost_icd.aarch64.json")
        self.assertEqual(panvk["kernelDevice"], "/dev/mali0")
        self.assertIn("PanVK-Universal", panvk["variants"])
        self.assertIn("PanVK-Universal", panvk["latest"])
        self.assertGreaterEqual(len(panvk["releases"]), 1)

        p_latest = panvk["latest"]["PanVK-Universal"]
        self.assertEqual(p_latest["flakeAttr"], "panvk-universal")
        self.assertEqual(p_latest["openglDriverAttr"], "opengl-driver-panvk-universal")
        self.assertTrue(p_latest["host"]["name"].lower().endswith("-adrenotools.zip"))
        self.assertTrue(p_latest["guest"]["name"].lower().endswith("-emulator.zip"))
        for side in ("host", "guest"):
            asset = p_latest[side]
            self.assertTrue(asset["url"].startswith("https://"))
            self.assertRegex(asset["sha256"], HEX64_RE)
            self.assertGreater(asset["size"], 0)
            self.assertNotIn("gamehub", asset["name"].lower())
            self.assertNotIn("winlator", asset["name"].lower())


if __name__ == "__main__":
    unittest.main()
