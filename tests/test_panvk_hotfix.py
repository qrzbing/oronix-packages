#!/usr/bin/env python3
"""Unit tests for PanVK hotfix overlay, 3-layer upstream fix verifier, and catalog validator."""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_catalog_flake as ccf  # noqa: E402
import check_panvk_upstream_fix as chk  # noqa: E402
import update_drivers as ud  # noqa: E402


def _sha(ch: str) -> str:
    return ch * 64


def _make_zip_with_so(so_bytes: bytes, member_name: str = "libvulkan_panfrost.so") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, so_bytes)
    return buf.getvalue()


def _sample_turnip_releases() -> list[dict[str, Any]]:
    return [
        {
            "tag_name": "v27.0.0-20261224-r2",
            "draft": False,
            "published_at": "2026-12-24T09:11:44Z",
            "assets": [
                {
                    "name": "Turnip-v27.0.0-20261224-r2.zip",
                    "browser_download_url": "https://example.invalid/turnip-host.zip",
                    "digest": f"sha256:{_sha('1')}",
                    "size": 2600000,
                },
                {
                    "name": "Turnip-v27.0.0-20261224-r2-Linux.zip",
                    "browser_download_url": "https://example.invalid/turnip-guest.zip",
                    "digest": f"sha256:{_sha('2')}",
                    "size": 3200000,
                },
            ],
        }
    ]


def _sample_panvk_releases(tag: str = "panvk-kbase-v26.3.1", published: str = "2026-10-31T07:28:55Z") -> list[dict[str, Any]]:
    return [
        {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "published_at": published,
            "html_url": f"https://github.com/zenithblue-oss/panvk-kbase-android/releases/tag/{tag}",
            "assets": [
                {
                    "name": f"Mesa-PanVK-Android-{tag}-795ca7ff-adrenotools.zip",
                    "browser_download_url": f"https://github.com/zenithblue-oss/panvk-kbase-android/releases/download/{tag}/Mesa-PanVK-Android-{tag}-795ca7ff-adrenotools.zip",
                    "digest": f"sha256:{_sha('a')}",
                    "size": 9482291,
                },
                {
                    "name": f"Mesa-PanVK-{tag}-795ca7ff-EMULATOR.zip",
                    "browser_download_url": f"https://github.com/zenithblue-oss/panvk-kbase-android/releases/download/{tag}/Mesa-PanVK-{tag}-795ca7ff-EMULATOR.zip",
                    "digest": f"sha256:{_sha('b')}",
                    "size": 9126227,
                },
            ],
        }
    ]


def _sample_hotfix(
    *,
    active: bool = True,
    with_host: bool = True,
    with_guest: bool = True,
    base_tag: str = "panvk-kbase-v27.0.0",
    hotfix_tag: str = "panvk-kbase-v27.0.0-oronix.1",
    date: str = "2026-12-25",
    upstream_repo: str = ud.DEFAULT_PANVK_REPO,
) -> dict[str, Any]:
    host_obj = (
        {
            "name": f"Mesa-PanVK-Android-{hotfix_tag}-adrenotools.zip",
            "url": f"https://github.com/qrzbing/oronix-packages/releases/download/{hotfix_tag}/Mesa-PanVK-Android-{hotfix_tag}-adrenotools.zip",
            "sha256": _sha("c"),
            "size": 9500001,
        }
        if with_host
        else None
    )
    guest_obj = (
        {
            "name": f"Mesa-PanVK-{hotfix_tag}-EMULATOR.zip",
            "url": f"https://github.com/qrzbing/oronix-packages/releases/download/{hotfix_tag}/Mesa-PanVK-{hotfix_tag}-EMULATOR.zip",
            "sha256": _sha("d"),
            "size": 9200002,
        }
        if with_guest
        else None
    )
    return {
        "schemaVersion": 1,
        "active": active,
        "reason": "Fix sync_file FD leak in kbase_cpu_sync_wait_one (upstream PR #66)",
        "upstreamRepo": upstream_repo,
        "trackingPr": 66,
        "baseUpstreamTag": base_tag,
        "hotfixTag": hotfix_tag,
        "date": date,
        "variant": ud.PANVK_VARIANT,
        "sides": {
            "host": host_obj,
            "guest": guest_obj,
        },
    }


# Realistic snippet of unfixed upstream 004-physical-device-kbase.patch:
# contains kbase_sync_file_waiter_free in finish() and import_sync_file(), NOT in wait_one().
UNFIXED_MONOLITHIC_PATCH = """\
diff --git a/src/panfrost/vulkan/panvk_physical_device.c b/src/panfrost/vulkan/panvk_physical_device.c
--- a/src/panfrost/vulkan/panvk_physical_device.c
+++ b/src/panfrost/vulkan/panvk_physical_device.c
@@ -370,6 +370,120 @@
+static void
+kbase_sync_file_waiter_free(struct kbase_cpu_sync *ks);
+
+static void
+kbase_cpu_sync_finish(struct vk_device *device, struct vk_sync *sync)
+{
+   struct kbase_cpu_sync *ks = container_of(sync, struct kbase_cpu_sync, sync);
+   kbase_sync_file_waiter_free(ks);
+}
+
+static VkResult
+kbase_cpu_sync_wait_one(struct vk_device *device, struct kbase_cpu_sync *ks,
+                        enum vk_sync_wait_flags wait_flags,
+                        uint64_t abs_timeout_ns)
+{
+   mtx_lock(&ks->mutex);
+   while (true) {
+      switch (ks->state) {
+      case KBASE_CPU_SYNC_PENDING: {
+         ks->state = KBASE_CPU_SYNC_WAITING;
+         mtx_unlock(&ks->mutex);
+         VkResult result = wait(data, targets, abs_timeout_ns);
+         mtx_lock(&ks->mutex);
+         if (result == VK_SUCCESS) {
+            ks->state = KBASE_CPU_SYNC_SIGNALED;
+            ks->pending_data = NULL;
+            ks->pending_wait = NULL;
+         }
+         mtx_unlock(&ks->mutex);
+         return result;
+      }
+      }
+   }
+}
+
+static VkResult
+kbase_cpu_sync_import_sync_file(struct vk_device *device, struct vk_sync *sync, int sync_file)
+{
+   int fd = dup(sync_file);
+   if (fd < 0)
+      return vk_errorf(device, VK_ERROR_OUT_OF_HOST_MEMORY, "dup() failed: %m");
+   kbase_sync_file_waiter_free(ks);
+   return VK_SUCCESS;
+}
"""

# Alternative fix folded into a monolithic patch (no PR #66, no F_DUPFD_CLOEXEC,
# just frees waiter inside kbase_cpu_sync_wait_one).
FIXED_ALT_MONOLITHIC_PATCH = UNFIXED_MONOLITHIC_PATCH.replace(
    "+         if (result == VK_SUCCESS) {\n",
    "+         if (result != VK_TIMEOUT)\n+            kbase_sync_file_waiter_free(ks);\n+         if (result == VK_SUCCESS) {\n",
)

# Standalone incremental patch matching upstream PR #66.
FIXED_PR66_PATCH = """\
diff --git a/src/panfrost/vulkan/panvk_physical_device.c b/src/panfrost/vulkan/panvk_physical_device.c
--- a/src/panfrost/vulkan/panvk_physical_device.c
+++ b/src/panfrost/vulkan/panvk_physical_device.c
@@ -870,6 +883,18 @@
          VkResult result = wait(data, targets, abs_timeout_ns);

          mtx_lock(&ks->mutex);
+         if (wait == kbase_sync_file_wait_func) {
+            if (ks->state != KBASE_CPU_SYNC_WAITING ||
+                ks->pending_data != data || ks->pending_wait != wait) {
+               kbase_sync_file_waiter_destroy(data);
+               continue;
+            }
+            if (result != VK_TIMEOUT)
+               kbase_sync_file_waiter_free(ks);
+         }
+
          if (result == VK_SUCCESS) {
             ks->state = KBASE_CPU_SYNC_SIGNALED;
@@ -1045,16 +1077,14 @@
-   int fd = dup(sync_file);
+   int fd = fcntl(sync_file, F_DUPFD_CLOEXEC, 0);
    if (fd < 0)
-      return vk_errorf(device, VK_ERROR_OUT_OF_HOST_MEMORY, "dup() failed: %m");
+      return vk_errorf(device, VK_ERROR_OUT_OF_HOST_MEMORY, "sync_file duplication failed: %m");
"""


class TestPanvkHotfixOverlay(unittest.TestCase):
    def test_inactive_hotfix_is_byte_for_byte_identical(self) -> None:
        turnip = _sample_turnip_releases()
        panvk = _sample_panvk_releases()
        inactive = _sample_hotfix(active=False, with_host=False, with_guest=False)

        cat_plain = ud.build_catalog(turnip, panvk_releases=panvk, download_fallback=False)
        cat_inactive = ud.build_catalog(
            turnip,
            panvk_releases=panvk,
            panvk_hotfix=inactive,
            download_fallback=False,
        )
        self.assertEqual(ud.format_catalog_json(cat_plain), ud.format_catalog_json(cat_inactive))

    def test_full_hotfix_overlay_preserves_upstream_repo_and_passes_validator(self) -> None:
        turnip = _sample_turnip_releases()
        panvk = _sample_panvk_releases()
        hotfix = _sample_hotfix(active=True, with_host=True, with_guest=True)

        cat = ud.build_catalog(
            turnip,
            panvk_releases=panvk,
            panvk_hotfix=hotfix,
            download_fallback=False,
        )
        pfam = cat["families"]["panvk"]
        self.assertEqual(pfam["upstreamRepo"], ud.DEFAULT_PANVK_REPO)

        latest = pfam["latest"]["PanVK-Universal"]
        self.assertEqual(latest["tag"], "panvk-kbase-v27.0.0-oronix.1")
        self.assertEqual(latest["date"], "2026-12-25")
        self.assertEqual(latest["flakeAttr"], "panvk-universal")
        self.assertEqual(latest["openglDriverAttr"], "opengl-driver-panvk-universal")
        self.assertEqual(latest["host"]["sha256"], _sha("c"))
        self.assertEqual(latest["host"]["tag"], "panvk-kbase-v27.0.0-oronix.1")
        self.assertEqual(latest["guest"]["sha256"], _sha("d"))
        self.assertEqual(latest["guest"]["tag"], "panvk-kbase-v27.0.0-oronix.1")

        # Hotfix prepended at releases[0], upstream preserved at releases[1].
        self.assertEqual(
            [r["tag"] for r in pfam["releases"]],
            ["panvk-kbase-v27.0.0-oronix.1", "panvk-kbase-v26.3.1"],
        )
        self.assertEqual(len(pfam["releases"][0]["host"]), 1)
        self.assertEqual(len(pfam["releases"][0]["guest"]), 1)
        self.assertEqual(pfam["releases"][0]["guest"][0]["flakeAttr"], "panvk-universal")
        self.assertEqual(pfam["releases"][0]["guest"][0]["openglDriverAttr"], "opengl-driver-panvk-universal")
        self.assertNotIn("flakeAttr", pfam["releases"][0]["host"][0])

        # Idempotent merge (no duplicate tag when applied twice).
        reapplied = ud.apply_panvk_hotfix(pfam, hotfix)
        self.assertEqual(
            [r["tag"] for r in reapplied["releases"]],
            ["panvk-kbase-v27.0.0-oronix.1", "panvk-kbase-v26.3.1"],
        )

        # Passes check_catalog_flake validators cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            hf_path = Path(tmp) / "panvk-hotfix.json"
            hf_path.write_text(json.dumps(hotfix), encoding="utf-8")
            errors: list[str] = []
            arm64_pkgs = {"panvk-universal", "opengl-driver-panvk-universal"}
            ccf._validate_driver_family("families.panvk", pfam, arm64_pkgs, errors)
            hf_errors, state = ccf.validate_panvk_hotfix_file(hf_path, cat)
            self.assertEqual(errors, [])
            self.assertEqual(hf_errors, [])
            self.assertEqual(state, "active")

    def test_guest_only_partial_overlay_keeps_upstream_host(self) -> None:
        turnip = _sample_turnip_releases()
        panvk = _sample_panvk_releases(tag="panvk-kbase-v27.0.0", published="2026-12-26T00:00:00Z")
        hotfix = _sample_hotfix(active=True, with_host=False, with_guest=True)

        cat = ud.build_catalog(
            turnip,
            panvk_releases=panvk,
            panvk_hotfix=hotfix,
            download_fallback=False,
        )
        pfam = cat["families"]["panvk"]
        self.assertEqual(pfam["upstreamRepo"], ud.DEFAULT_PANVK_REPO)

        latest = pfam["latest"]["PanVK-Universal"]
        # Host stays on upstream v27.0.0, guest uses hotfix v27.0.0-oronix.1.
        self.assertEqual(latest["host"]["tag"], "panvk-kbase-v27.0.0")
        self.assertEqual(latest["host"]["sha256"], _sha("a"))
        self.assertEqual(latest["guest"]["tag"], "panvk-kbase-v27.0.0-oronix.1")
        self.assertEqual(latest["guest"]["sha256"], _sha("d"))
        self.assertEqual(latest["tag"], "panvk-kbase-v27.0.0-oronix.1")

        self.assertEqual(pfam["releases"][0]["tag"], "panvk-kbase-v27.0.0-oronix.1")
        self.assertEqual(pfam["releases"][0]["host"], [])
        self.assertEqual(len(pfam["releases"][0]["guest"]), 1)

        with tempfile.TemporaryDirectory() as tmp:
            hf_path = Path(tmp) / "panvk-hotfix.json"
            hf_path.write_text(json.dumps(hotfix), encoding="utf-8")
            errors: list[str] = []
            ccf._validate_driver_family(
                "families.panvk",
                pfam,
                {"panvk-universal", "opengl-driver-panvk-universal"},
                errors,
            )
            hf_errors, state = ccf.validate_panvk_hotfix_file(hf_path, cat)
            self.assertEqual(errors, [])
            self.assertEqual(hf_errors, [])
            self.assertEqual(state, "active")

    def test_invalid_hotfix_overlays_rejected(self) -> None:
        pfam, _ = ud.build_panvk_family(_sample_panvk_releases(), download_fallback=False)

        # 1. Non-HTTPS URL
        bad_http = _sample_hotfix(active=True)
        bad_http["sides"]["host"]["url"] = "http://insecure.example/host.zip"
        with self.assertRaisesRegex(ValueError, "https://"):
            ud.apply_panvk_hotfix(pfam, bad_http)

        # 2. Invalid SHA-256
        bad_sha = _sample_hotfix(active=True)
        bad_sha["sides"]["guest"]["sha256"] = "not-a-valid-sha"
        with self.assertRaisesRegex(ValueError, "sha256"):
            ud.apply_panvk_hotfix(pfam, bad_sha)

        # 3. Uppercase SHA-256 rejected
        upper_sha = _sample_hotfix(active=True)
        upper_sha["sides"]["guest"]["sha256"] = "A" * 64
        with self.assertRaisesRegex(ValueError, "sha256"):
            ud.apply_panvk_hotfix(pfam, upper_sha)

        # 4. Mismatched upstreamRepo rejected
        bad_repo = _sample_hotfix(active=True, upstream_repo="qrzbing/oronix-packages")
        with self.assertRaisesRegex(ValueError, "upstreamRepo"):
            ud.apply_panvk_hotfix(pfam, bad_repo)

        # 5. Active with both sides null rejected
        empty_active = _sample_hotfix(active=True, with_host=False, with_guest=False)
        with self.assertRaisesRegex(ValueError, "at least one"):
            ud.apply_panvk_hotfix(pfam, empty_active)

        # 6. Non-positive or bool size rejected
        bool_size = _sample_hotfix(active=True)
        bool_size["sides"]["host"]["size"] = True
        with self.assertRaisesRegex(ValueError, "size"):
            ud.apply_panvk_hotfix(pfam, bool_size)

    def test_validator_detects_active_hotfix_drift_against_drivers_json(self) -> None:
        turnip = _sample_turnip_releases()
        panvk = _sample_panvk_releases()
        hotfix = _sample_hotfix(active=True)
        # Build catalog WITHOUT hotfix, then validate with active hotfix -> must fail!
        cat_without = ud.build_catalog(turnip, panvk_releases=panvk, download_fallback=False)
        with tempfile.TemporaryDirectory() as tmp:
            hf_path = Path(tmp) / "panvk-hotfix.json"
            hf_path.write_text(json.dumps(hotfix), encoding="utf-8")
            hf_errors, state = ccf.validate_panvk_hotfix_file(hf_path, cat_without)
            self.assertEqual(state, "active")
            self.assertTrue(hf_errors)
            self.assertTrue(any("panvk-hotfix" in e for e in hf_errors))

    def test_cli_panvk_hotfix_flags_and_disable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            t_in = tmp_path / "turnip.json"
            p_in = tmp_path / "panvk.json"
            out = tmp_path / "drivers.json"
            hf = tmp_path / "panvk-hotfix.json"
            t_in.write_text(json.dumps(_sample_turnip_releases()), encoding="utf-8")
            p_in.write_text(json.dumps(_sample_panvk_releases()), encoding="utf-8")
            hf.write_text(json.dumps(_sample_hotfix(active=True)), encoding="utf-8")

            # Implicitly loads sibling panvk-hotfix.json next to --output.
            rc = ud.main([
                "--input-file", str(t_in),
                "--panvk-input-file", str(p_in),
                "--output", str(out),
                "--no-download-fallback",
            ])
            self.assertEqual(rc, 0)
            parsed = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(
                parsed["families"]["panvk"]["latest"]["PanVK-Universal"]["tag"],
                "panvk-kbase-v27.0.0-oronix.1",
            )

            # Explicit --no-panvk-hotfix disables sibling overlay.
            rc2 = ud.main([
                "--input-file", str(t_in),
                "--panvk-input-file", str(p_in),
                "--output", str(out),
                "--no-panvk-hotfix",
                "--no-download-fallback",
            ])
            self.assertEqual(rc2, 0)
            parsed2 = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(
                parsed2["families"]["panvk"]["latest"]["PanVK-Universal"]["tag"],
                "panvk-kbase-v26.3.1",
            )

            # Explicit --panvk-hotfix "" also disables sibling overlay.
            rc3 = ud.main([
                "--input-file", str(t_in),
                "--panvk-input-file", str(p_in),
                "--output", str(out),
                "--panvk-hotfix", "",
                "--check",
                "--no-download-fallback",
            ])
            self.assertEqual(rc3, 0)

    def test_live_panvk_hotfix_json_valid(self) -> None:
        hotfix_path = REPO_ROOT / "drivers" / "panvk-hotfix.json"
        drivers_path = REPO_ROOT / "drivers" / "drivers.json"
        self.assertTrue(hotfix_path.is_file())
        hotfix = ud.load_panvk_hotfix(hotfix_path)
        drivers = json.loads(drivers_path.read_text(encoding="utf-8"))
        errors, state = ccf.validate_panvk_hotfix_file(hotfix_path, drivers)
        self.assertEqual(errors, [])
        self.assertEqual(hotfix["upstreamRepo"], ud.DEFAULT_PANVK_REPO)
        self.assertIn(state, ("active", "inactive"))


class TestCheckPanvkUpstreamFix(unittest.TestCase):
    def _mock_fetchers(
        self,
        *,
        json_map: dict[str, Any],
        text_map: dict[str, str] | None = None,
        bytes_map: dict[str, bytes] | None = None,
    ):
        text_map = text_map or {}
        bytes_map = bytes_map or {}

        def fetch_json(url: str) -> Any:
            if url not in json_map:
                raise AssertionError(f"Unexpected JSON fetch: {url}")
            val = json_map[url]
            if isinstance(val, Exception):
                raise val
            return copy.deepcopy(val)

        def fetch_text(url: str) -> str:
            if url not in text_map:
                raise AssertionError(f"Unexpected text fetch: {url}")
            return text_map[url]

        def fetch_bytes(url: str) -> bytes:
            if url not in bytes_map:
                raise AssertionError(f"Unexpected bytes fetch: {url}")
            return bytes_map[url]

        return fetch_json, fetch_text, fetch_bytes

    def test_noop_when_inactive_or_no_newer_upstream_tag(self) -> None:
        fj, ft, fb = self._mock_fetchers(json_map={})
        inactive = _sample_hotfix(active=False, with_host=False, with_guest=False)
        res_inactive = chk.evaluate_switchback(inactive, [], fetch_json=fj, fetch_text=ft, fetch_bytes=fb)
        self.assertEqual(res_inactive["action"], "noop")

        # Active hotfix targeting v27.0.0 while upstream only has stable v26.3.1 (+ newer prerelease).
        active = _sample_hotfix(active=True, base_tag="panvk-kbase-v27.0.0")
        releases = [
            {
                "tag_name": "panvk-kbase-v27.1.0-rc1",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-26T00:00:00Z",
                "assets": [],
            },
            *_sample_panvk_releases(tag="panvk-kbase-v26.3.1", published="2026-10-31T07:28:55Z"),
        ]
        res_older = chk.evaluate_switchback(active, releases, fetch_json=fj, fetch_text=ft, fetch_bytes=fb)
        self.assertEqual(res_older["action"], "noop")
        self.assertEqual(res_older["upstream_tag"], "panvk-kbase-v26.3.1")

    def test_warn_unfixed_release_when_l1_and_l2_negative(self) -> None:
        repo = ud.DEFAULT_PANVK_REPO
        tag = "panvk-kbase-v27.0.1"
        hotfix = _sample_hotfix(active=True, base_tag="panvk-kbase-v27.0.0")
        releases = _sample_panvk_releases(tag=tag, published="2026-12-28T00:00:00Z")

        json_map = {
            f"https://api.github.com/repos/{repo}/pulls/66": {
                "number": 66,
                "state": "open",
                "merged": False,
                "merge_commit_sha": "f453cbea53c3e2f98a8f5a08319c8d9483f673bb",
            },
            f"https://api.github.com/repos/{repo}/git/trees/{tag}?recursive=1": {
                "tree": [
                    {"path": "patches/kbase-common/004-physical-device-kbase.patch", "type": "blob"},
                    {"path": "patches/README.md", "type": "blob"},
                ]
            },
        }
        text_map = {
            f"https://raw.githubusercontent.com/{repo}/{tag}/patches/kbase-common/004-physical-device-kbase.patch": UNFIXED_MONOLITHIC_PATCH,
        }
        fj, ft, fb = self._mock_fetchers(json_map=json_map, text_map=text_map)

        res = chk.evaluate_switchback(hotfix, releases, fetch_json=fj, fetch_text=ft, fetch_bytes=fb)
        self.assertEqual(res["action"], "warn_unfixed_release")
        self.assertFalse(res["verified_fixed"])
        self.assertFalse(res["layers"]["layer1"]["passed"])
        self.assertFalse(res["layers"]["layer2"]["passed"])
        self.assertIn("@qrzbing", res["issue_body"])
        self.assertIn(tag, res["issue_title"])
        self.assertIn("build-panvk-hotfix.yml", res["issue_body"])
        self.assertIn(f"<!-- panvk-hotfix-event:warn_unfixed_release:{tag} -->", res["issue_body"])

    def test_switchback_host_only_when_pr66_merged_android_only(self) -> None:
        repo = ud.DEFAULT_PANVK_REPO
        tag = "panvk-kbase-v27.0.0"
        merge_sha = "abc1234567890def"
        hotfix = _sample_hotfix(active=True, with_host=True, with_guest=True, base_tag="panvk-kbase-v27.0.0")
        # Upstream release has ONLY adrenotools.zip (Android host), NO EMULATOR.zip!
        releases = [
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-27T00:00:00Z",
                "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                "assets": [
                    {
                        "name": f"Mesa-PanVK-Android-{tag}-deadbeef-adrenotools.zip",
                        "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/Mesa-PanVK-Android-{tag}-deadbeef-adrenotools.zip",
                        "digest": f"sha256:{_sha('e')}",
                        "size": 9600000,
                    },
                    {
                        "name": f"Mesa-PanVK-Android-{tag}-deadbeef-gamehub.zip",
                        "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/Mesa-PanVK-Android-{tag}-deadbeef-gamehub.zip",
                        "digest": f"sha256:{_sha('f')}",
                        "size": 9600100,
                    },
                ],
            }
        ]
        json_map = {
            f"https://api.github.com/repos/{repo}/pulls/66": {
                "number": 66,
                "state": "closed",
                "merged": True,
                "merge_commit_sha": merge_sha,
            },
            f"https://api.github.com/repos/{repo}/compare/{merge_sha}...{tag}": {
                "status": "ahead",
            },
            f"https://api.github.com/repos/{repo}/git/trees/{tag}?recursive=1": {
                "tree": [],
            },
        }
        fj, ft, fb = self._mock_fetchers(json_map=json_map)

        res = chk.evaluate_switchback(hotfix, releases, fetch_json=fj, fetch_text=ft, fetch_bytes=fb)
        self.assertEqual(res["action"], "switchback_host_only")
        self.assertTrue(res["verified_fixed"])
        self.assertTrue(res["layers"]["layer1"]["passed"])
        self.assertEqual(res["branch_name"], f"chore/panvk-switchback-{tag}")

        updated = res["updated_hotfix"]
        self.assertIsNotNone(updated)
        self.assertTrue(updated["active"])
        self.assertIsNone(updated["sides"]["host"])
        self.assertEqual(updated["sides"]["guest"], hotfix["sides"]["guest"])

    def test_switchback_full_via_layer2_alternative_fix_without_pr66(self) -> None:
        repo = ud.DEFAULT_PANVK_REPO
        tag = "panvk-kbase-v27.0.1"
        hotfix = _sample_hotfix(active=True, with_host=True, with_guest=True, base_tag="panvk-kbase-v27.0.0")
        releases = _sample_panvk_releases(tag=tag, published="2026-12-29T00:00:00Z")

        json_map = {
            f"https://api.github.com/repos/{repo}/pulls/66": {
                "number": 66,
                "state": "closed",
                "merged": False,
                "merge_commit_sha": None,
            },
            f"https://api.github.com/repos/{repo}/git/trees/{tag}?recursive=1": {
                "tree": [
                    {
                        "path": "patches/mesa-27/port-series/csf-v11/0002-panvk-core-device-wsi-and-memory.patch",
                        "type": "blob",
                    }
                ]
            },
        }
        text_map = {
            f"https://raw.githubusercontent.com/{repo}/{tag}/patches/mesa-27/port-series/csf-v11/0002-panvk-core-device-wsi-and-memory.patch": FIXED_ALT_MONOLITHIC_PATCH,
        }
        # Even if binary still says "dup() failed: %m", an alternative fix that kept dup()
        # and freed waiter in kbase_cpu_sync_wait_one must NOT be falsely rejected.
        bytes_map = {
            releases[0]["assets"][0]["browser_download_url"]: _make_zip_with_so(b"\x7fELF...dup() failed: %m\x00"),
            releases[0]["assets"][1]["browser_download_url"]: _make_zip_with_so(b"\x7fELF...dup() failed: %m\x00"),
        }
        fj, ft, fb = self._mock_fetchers(json_map=json_map, text_map=text_map, bytes_map=bytes_map)

        res = chk.evaluate_switchback(
            hotfix,
            releases,
            fetch_json=fj,
            fetch_text=ft,
            fetch_bytes=fb,
            verify_binary=True,
        )
        self.assertEqual(res["action"], "switchback_full")
        self.assertTrue(res["verified_fixed"])
        self.assertFalse(res["layers"]["layer1"]["passed"])
        self.assertTrue(res["layers"]["layer2"]["passed"])
        self.assertTrue(res["layers"]["layer2"]["signals"]["wait_one_waiter_free"])

        updated = res["updated_hotfix"]
        self.assertFalse(updated["active"])
        self.assertIsNone(updated["sides"]["host"])
        self.assertIsNone(updated["sides"]["guest"])
        self.assertEqual(updated["resolvedByUpstreamTag"], tag)

    def test_upstream_fixed_missing_guest_when_only_guest_overridden(self) -> None:
        repo = ud.DEFAULT_PANVK_REPO
        tag = "panvk-kbase-v27.0.1"
        hotfix = _sample_hotfix(active=True, with_host=False, with_guest=True, base_tag="panvk-kbase-v27.0.0")
        releases = [
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-29T00:00:00Z",
                "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
                "assets": [
                    {
                        "name": f"Mesa-PanVK-Android-{tag}-deadbeef-adrenotools.zip",
                        "browser_download_url": f"https://github.com/{repo}/releases/download/{tag}/Mesa-PanVK-Android-{tag}-deadbeef-adrenotools.zip",
                        "digest": f"sha256:{_sha('e')}",
                        "size": 9600000,
                    }
                ],
            }
        ]
        json_map = {
            f"https://api.github.com/repos/{repo}/pulls/66": {
                "number": 66,
                "state": "open",
                "merged": False,
            },
            f"https://api.github.com/repos/{repo}/git/trees/{tag}?recursive=1": {
                "tree": [
                    {"path": "patches/jm-v7-wip/0176-kbase-close-imported-sync-files.patch", "type": "blob"},
                ]
            },
        }
        text_map = {
            f"https://raw.githubusercontent.com/{repo}/{tag}/patches/jm-v7-wip/0176-kbase-close-imported-sync-files.patch": FIXED_PR66_PATCH,
        }
        fj, ft, fb = self._mock_fetchers(json_map=json_map, text_map=text_map)

        res = chk.evaluate_switchback(hotfix, releases, fetch_json=fj, fetch_text=ft, fetch_bytes=fb)
        self.assertEqual(res["action"], "upstream_fixed_missing_guest")
        self.assertTrue(res["verified_fixed"])
        self.assertTrue(res["layers"]["layer2"]["passed"])
        self.assertIn("@qrzbing", res["issue_body"])
        self.assertIn("EMULATOR.zip", res["issue_body"])
        self.assertIn(f"<!-- panvk-hotfix-event:upstream_fixed_missing_guest:{tag} -->", res["issue_body"])

    def test_layer3_binary_rodata_scan_positive_negative_and_contradiction(self) -> None:
        fixed_zip = _make_zip_with_so(b"\x7fELF\x00sync_file duplication failed: %m\x00")
        unfixed_zip = _make_zip_with_so(b"\x7fELF\x00dup() failed: %m\x00")
        inconclusive_zip = _make_zip_with_so(b"\x7fELF\x00nothing-here\x00")

        r_fixed = chk.verify_binary_zip_bytes(fixed_zip)
        self.assertEqual(r_fixed["status"], "fixed")
        self.assertTrue(r_fixed["passed"])
        self.assertTrue(r_fixed["has_fixed_marker"])
        self.assertFalse(r_fixed["has_unfixed_marker"])

        r_unfixed = chk.verify_binary_zip_bytes(unfixed_zip)
        self.assertEqual(r_unfixed["status"], "unfixed")
        self.assertFalse(r_unfixed["passed"])
        self.assertFalse(r_unfixed["has_fixed_marker"])
        self.assertTrue(r_unfixed["has_unfixed_marker"])

        r_inc = chk.verify_binary_zip_bytes(inconclusive_zip)
        self.assertEqual(r_inc["status"], "inconclusive")
        self.assertFalse(r_inc["passed"])

        # Contradiction: Layer 1 says PR #66 merged, but binary still contains "dup() failed: %m"!
        repo = ud.DEFAULT_PANVK_REPO
        tag = "panvk-kbase-v27.0.1"
        merge_sha = "1122334455667788"
        hotfix = _sample_hotfix(active=True, base_tag="panvk-kbase-v27.0.0")
        releases = _sample_panvk_releases(tag=tag, published="2026-12-29T00:00:00Z")
        json_map = {
            f"https://api.github.com/repos/{repo}/pulls/66": {
                "number": 66,
                "state": "closed",
                "merged": True,
                "merge_commit_sha": merge_sha,
            },
            f"https://api.github.com/repos/{repo}/compare/{merge_sha}...{tag}": {"status": "identical"},
            f"https://api.github.com/repos/{repo}/git/trees/{tag}?recursive=1": {"tree": []},
        }
        bytes_map = {
            releases[0]["assets"][0]["browser_download_url"]: unfixed_zip,
            releases[0]["assets"][1]["browser_download_url"]: unfixed_zip,
        }
        fj, ft, fb = self._mock_fetchers(json_map=json_map, bytes_map=bytes_map)
        res = chk.evaluate_switchback(
            hotfix,
            releases,
            fetch_json=fj,
            fetch_text=ft,
            fetch_bytes=fb,
            verify_binary=True,
        )
        self.assertEqual(res["action"], "warn_unfixed_release")
        self.assertFalse(res["verified_fixed"])
        self.assertEqual(res["layers"]["layer3"]["binary_status"], "unfixed")

    def test_cli_apply_switchback_partial_and_full(self) -> None:
        repo = ud.DEFAULT_PANVK_REPO
        tag_partial = "panvk-kbase-v27.0.0"
        tag_full = "panvk-kbase-v27.0.1"
        merge_sha = "feedfacecafebeef"
        fixed_zip = _make_zip_with_so(b"\x7fELF\x00sync_file duplication failed: %m\x00")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hf_path = tmp_path / "panvk-hotfix.json"
            out_json = tmp_path / "result.json"
            initial_hf = _sample_hotfix(active=True, with_host=True, with_guest=True, base_tag=tag_partial)
            hf_path.write_text(json.dumps(initial_hf, indent=2) + "\n", encoding="utf-8")

            # Step 1: Partial host-only switchback via CLI --apply-switchback
            partial_releases = [
                {
                    "tag_name": tag_partial,
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-27T00:00:00Z",
                    "assets": [
                        {
                            "name": f"Mesa-PanVK-Android-{tag_partial}-1234abcd-adrenotools.zip",
                            "browser_download_url": f"https://example.invalid/{tag_partial}-host.zip",
                            "digest": f"sha256:{_sha('e')}",
                            "size": 9500000,
                        }
                    ],
                }
            ]
            fj1, ft1, fb1 = self._mock_fetchers(
                json_map={
                    f"https://api.github.com/repos/{repo}/releases?per_page=30": partial_releases,
                    f"https://api.github.com/repos/{repo}/pulls/66": {
                        "number": 66,
                        "state": "closed",
                        "merged": True,
                        "merge_commit_sha": merge_sha,
                    },
                    f"https://api.github.com/repos/{repo}/compare/{merge_sha}...{tag_partial}": {"status": "ahead"},
                    f"https://api.github.com/repos/{repo}/git/trees/{tag_partial}?recursive=1": {"tree": []},
                },
                bytes_map={f"https://example.invalid/{tag_partial}-host.zip": fixed_zip},
            )
            rc1 = chk.main(
                ["--hotfix", str(hf_path), "--verify-binary", "--apply-switchback", "--output-json", str(out_json)],
                fetch_json=fj1,
                fetch_text=ft1,
                fetch_bytes=fb1,
            )
            self.assertEqual(rc1, 0)
            res1 = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(res1["action"], "switchback_host_only")
            self.assertTrue(res1["applied"])

            mutated1 = ud.load_panvk_hotfix(hf_path)
            self.assertTrue(mutated1["active"])
            self.assertIsNone(mutated1["sides"]["host"])
            self.assertEqual(mutated1["sides"]["guest"], initial_hf["sides"]["guest"])

            # Step 2: Full switchback once v27.0.1 ships EMULATOR.zip too
            full_releases = _sample_panvk_releases(tag=tag_full, published="2026-12-30T00:00:00Z")
            fj2, ft2, fb2 = self._mock_fetchers(
                json_map={
                    f"https://api.github.com/repos/{repo}/releases?per_page=30": full_releases,
                    f"https://api.github.com/repos/{repo}/pulls/66": {
                        "number": 66,
                        "state": "closed",
                        "merged": True,
                        "merge_commit_sha": merge_sha,
                    },
                    f"https://api.github.com/repos/{repo}/compare/{merge_sha}...{tag_full}": {"status": "ahead"},
                    f"https://api.github.com/repos/{repo}/git/trees/{tag_full}?recursive=1": {"tree": []},
                },
                bytes_map={
                    full_releases[0]["assets"][0]["browser_download_url"]: fixed_zip,
                    full_releases[0]["assets"][1]["browser_download_url"]: fixed_zip,
                },
            )
            rc2 = chk.main(
                ["--hotfix", str(hf_path), "--verify-binary", "--apply-switchback", "--output-json", str(out_json)],
                fetch_json=fj2,
                fetch_text=ft2,
                fetch_bytes=fb2,
            )
            self.assertEqual(rc2, 0)
            res2 = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(res2["action"], "switchback_full")
            self.assertTrue(res2["applied"])

            mutated2 = ud.load_panvk_hotfix(hf_path)
            self.assertFalse(mutated2["active"])
            self.assertIsNone(mutated2["sides"]["host"])
            self.assertIsNone(mutated2["sides"]["guest"])
            self.assertEqual(mutated2["resolvedByUpstreamTag"], tag_full)


if __name__ == "__main__":
    unittest.main()
