#!/usr/bin/env python3
"""Offline unit tests for scripts/sync_upstream_tools.py and live vendored tree validation."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sync_upstream_tools as sut  # noqa: E402


def _create_isolated_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Copy live pkgs/{usb-tools,wm-niri} into a temp repo and mirror matching local upstreams."""
    repo_root = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "pkgs" / "usb-tools", repo_root / "pkgs" / "usb-tools")
    shutil.copytree(REPO_ROOT / "pkgs" / "wm-niri", repo_root / "pkgs" / "wm-niri")

    usbbridge_dir = tmp_path / "oronix-usbbridge"
    usb_cli = usbbridge_dir / "cli"
    usb_cli.mkdir(parents=True)
    for name in sut.TARGETS_BY_NAME["usb-tools"].files:
        shutil.copyfile(REPO_ROOT / "pkgs" / "usb-tools" / "src" / name, usb_cli / name)
    # Extra non-allowlisted build artifact that must never be vendored.
    (usb_cli / "oronix-usb").write_bytes(b"\x7fELFfake-binary")

    oronix_dir = tmp_path / "oronix"
    wm_dir = oronix_dir / "wm" / "oronix-wm-niri"
    wm_dir.mkdir(parents=True)
    for name in sut.TARGETS_BY_NAME["wm-niri"].files:
        shutil.copyfile(REPO_ROOT / "pkgs" / "wm-niri" / name, wm_dir / name)
    # Extra non-allowlisted files that must never be vendored.
    (wm_dir / "README.md").write_text("# upstream readme\n", encoding="utf-8")
    (wm_dir / "flake.nix").write_text("{ }\n", encoding="utf-8")
    (wm_dir / ".gitignore").write_text("oronix-wm-niri\n", encoding="utf-8")

    return repo_root, usbbridge_dir, oronix_dir


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            snap[path.relative_to(root).as_posix()] = path.read_bytes()
    return snap


class TestTagAndUrlValidation(unittest.TestCase):
    def test_validate_tag_accepts_strict_semver(self) -> None:
        for tag in ("v0.0.1", "v1.0.0", "v0.5.10", "v12.34.56"):
            with self.subTest(tag=tag):
                self.assertEqual(sut.validate_tag(tag), tag)

    def test_validate_tag_rejects_prerelease_and_malformed(self) -> None:
        bad_tags: list[Any] = [
            "",
            "1.0.0",
            "v1.0",
            "v1.0.0.0",
            "v1.0.0-rc1",
            "v1.0.0-beta.1",
            "v1.0.0+meta",
            "v1.0.0\n",
            " v1.0.0",
            "../v1.0.0",
            "v1.0.0/cli",
            "main",
            None,
            123,
        ]
        for bad in bad_tags:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sut.validate_tag(bad)

    def test_select_latest_stable_tag_filters_drafts_and_prereleases(self) -> None:
        releases = [
            {"tag_name": "v9.9.9", "draft": True, "prerelease": False},
            {"tag_name": "v8.8.8", "draft": False, "prerelease": True},
            {"tag_name": "v7.7.7-rc1", "draft": False, "prerelease": False},
            {"tag_name": "v6.6.6", "draft": "false", "prerelease": False},
            {"tag_name": "release-2026", "draft": False, "prerelease": False},
            {"tag_name": "v1.2.0", "draft": False, "prerelease": False},
            {"tag_name": "v1.10.0", "draft": False, "prerelease": False},
            {"tag_name": "v1.0.9", "draft": False, "prerelease": False},
        ]
        self.assertEqual(sut.select_latest_stable_tag(releases), "v1.10.0")

    def test_select_latest_stable_tag_rejects_empty_or_non_list(self) -> None:
        for payload in (
            [],
            [{"tag_name": "v1.0.0-rc1", "draft": False, "prerelease": True}],
            [{"tag_name": "v1.0.0", "draft": True, "prerelease": False}],
            {"message": "rate limit exceeded"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    sut.select_latest_stable_tag(payload)

    def test_validate_https_url_strict(self) -> None:
        self.assertTrue(
            sut.validate_https_url("https://api.github.com/repos/Era-Nova/oronix/releases?per_page=20")
        )
        self.assertTrue(
            sut.validate_https_url(
                "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/wm/oronix-wm-niri/Makefile"
            )
        )
        for bad_url in (
            "http://api.github.com/repos/Era-Nova/oronix/releases",
            "file:///etc/passwd",
            "https://evil.example.com/Era-Nova/oronix/v0.5.10/Makefile",
            "https://user:pass@api.github.com/repos/Era-Nova/oronix/releases",
            "https://api.github.com:8443/repos/Era-Nova/oronix/releases",
            "https://api.github.com:/repos/Era-Nova/oronix/releases",
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/../secret",
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/%2e%2e/secret",
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/a\\b",
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/Makefile#frag",
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/a b",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    sut.validate_https_url(bad_url)

    def test_redirect_handler_blocks_disallowed_hosts_and_strips_auth_off_api_host(self) -> None:
        import urllib.request

        handler = sut._StrictHttpsRedirectHandler()
        orig_req = urllib.request.Request(
            "https://api.github.com/repos/Era-Nova/oronix/releases?per_page=100",
            headers={"Authorization": "Bearer secret-token", "User-Agent": "test"},
        )
        # Redirect to raw.githubusercontent.com strips Authorization header
        raw_req = handler.redirect_request(
            orig_req,
            None,
            302,
            "Found",
            {},
            "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/wm/oronix-wm-niri/Makefile",
        )
        self.assertIsNotNone(raw_req)
        assert raw_req is not None
        self.assertFalse(raw_req.has_header("Authorization"))
        # Redirect to non-HTTPS or untrusted host raises ValueError
        for evil in (
            "http://api.github.com/repos/Era-Nova/oronix/releases",
            "https://evil.example.com/steal",
        ):
            with self.assertRaises(ValueError):
                handler.redirect_request(orig_req, None, 302, "Found", {}, evil)


class TestDefaultNixUpdate(unittest.TestCase):
    def test_update_usb_tools_default_nix_and_idempotency(self) -> None:
        orig = (REPO_ROOT / "pkgs" / "usb-tools" / "default.nix").read_text(encoding="utf-8")
        self.assertEqual(sut.extract_nix_version(orig), "1.0.0")

        updated = sut.update_default_nix_text(
            orig,
            repo="Era-Nova/oronix-usbbridge",
            subdir="cli",
            tag="v1.2.3",
        )
        self.assertEqual(sut.extract_nix_version(updated), "1.2.3")
        self.assertIn('version = "1.2.3";', updated)
        self.assertIn("# Upstream synced tag: Era-Nova/oronix-usbbridge@v1.2.3 (cli/)", updated)
        self.assertIn("https://github.com/Era-Nova/oronix-usbbridge/tree/v1.2.3/cli", updated)
        self.assertIn('pname = "oronix-usb-tools";', updated)
        self.assertIn("canExecute", updated)

        # Idempotent re-application.
        again = sut.update_default_nix_text(
            updated,
            repo="Era-Nova/oronix-usbbridge",
            subdir="cli",
            tag="v1.2.3",
        )
        self.assertEqual(again, updated)

        # Subsequent tag updates comment in place without duplicating it.
        bumped = sut.update_default_nix_text(
            updated,
            repo="Era-Nova/oronix-usbbridge",
            subdir="cli",
            tag="v1.3.0",
        )
        self.assertEqual(bumped.count("# Upstream synced tag:"), 1)
        self.assertIn("# Upstream synced tag: Era-Nova/oronix-usbbridge@v1.3.0 (cli/)", bumped)
        self.assertEqual(sut.extract_nix_version(bumped), "1.3.0")

    def test_update_wm_niri_default_nix_and_idempotency(self) -> None:
        orig = (REPO_ROOT / "pkgs" / "wm-niri" / "default.nix").read_text(encoding="utf-8")
        self.assertEqual(sut.extract_nix_version(orig), "0.1.0")

        updated = sut.update_default_nix_text(
            orig,
            repo="Era-Nova/oronix",
            subdir="wm/oronix-wm-niri",
            tag="v0.5.11",
        )
        self.assertEqual(sut.extract_nix_version(updated), "0.5.11")
        self.assertIn("# Upstream synced tag: Era-Nova/oronix@v0.5.11 (wm/oronix-wm-niri/)", updated)
        self.assertIn("{ pkgs, lib }:", updated)
        self.assertIn('pname = "oronix-wm-niri";', updated)
        self.assertIn('make install PREFIX="$out"', updated)

        bumped = sut.update_default_nix_text(
            updated,
            repo="Era-Nova/oronix",
            subdir="wm/oronix-wm-niri",
            tag="v0.5.12",
        )
        self.assertEqual(bumped.count("# Upstream synced tag:"), 1)
        self.assertEqual(sut.extract_nix_version(bumped), "0.5.12")

    def test_extract_nix_version_rejects_missing_or_duplicate(self) -> None:
        with self.assertRaises(ValueError):
            sut.extract_nix_version('{ pname = "foo"; }\n')
        with self.assertRaises(ValueError):
            sut.extract_nix_version('  version = "1.0.0";\n  version = "2.0.0";\n')


class TestLocalSyncAndIdempotency(unittest.TestCase):
    def test_byte_identical_sync_is_complete_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            before = _snapshot_tree(repo_root)
            usb_nix_mtime = (repo_root / "pkgs" / "usb-tools" / "default.nix").stat().st_mtime_ns
            wm_nix_mtime = (repo_root / "pkgs" / "wm-niri" / "default.nix").stat().st_mtime_ns

            report = sut.sync_upstream_tools(
                repo_root=repo_root,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag="v1.0.0",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.10",
            )
            self.assertFalse(report["changed"])
            self.assertEqual(report["changed_files"], [])
            self.assertEqual(report["pr_title"], "")
            self.assertEqual(report["pr_body"], "")
            for name in ("usb-tools", "wm-niri"):
                self.assertFalse(report["targets"][name]["changed"])
                self.assertEqual(report["targets"][name]["changed_files"], [])
                self.assertEqual(report["targets"][name]["pr_title"], "")
                self.assertEqual(report["targets"][name]["pr_body"], "")

            self.assertEqual(_snapshot_tree(repo_root), before)
            self.assertEqual(
                (repo_root / "pkgs" / "usb-tools" / "default.nix").stat().st_mtime_ns,
                usb_nix_mtime,
            )
            self.assertEqual(
                (repo_root / "pkgs" / "wm-niri" / "default.nix").stat().st_mtime_ns,
                wm_nix_mtime,
            )

    def test_wm_niri_tag_only_bump_makes_zero_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            before = _snapshot_tree(repo_root)

            report = sut.sync_upstream_tools(
                repo_root=repo_root,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag="v1.0.0",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.11",
            )
            self.assertFalse(report["changed"])
            self.assertFalse(report["targets"]["wm-niri"]["changed"])
            self.assertEqual(_snapshot_tree(repo_root), before)

    def test_usb_tools_version_only_bump_updates_default_nix_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))

            report1 = sut.sync_upstream_tools(
                repo_root=repo_root,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag="v1.0.1",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.10",
            )
            self.assertTrue(report1["changed"])
            self.assertTrue(report1["targets"]["usb-tools"]["changed"])
            self.assertEqual(report1["targets"]["usb-tools"]["changed_files"], ["pkgs/usb-tools/default.nix"])
            self.assertFalse(report1["targets"]["wm-niri"]["changed"])

            usb_nix = (repo_root / "pkgs" / "usb-tools" / "default.nix").read_text(encoding="utf-8")
            self.assertEqual(sut.extract_nix_version(usb_nix), "1.0.1")

            report2 = sut.sync_upstream_tools(
                repo_root=repo_root,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag="v1.0.1",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.10",
            )
            self.assertFalse(report2["changed"])
            self.assertEqual(report2["changed_files"], [])

    def test_actual_file_updates_sync_default_nix_and_preserve_wm_niri_default_nix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)

            usb_c = usbbridge_dir / "cli" / "oronix-usb.c"
            usb_c.write_bytes(usb_c.read_bytes() + b"\n/* sync test usb */\n")

            wm_c = oronix_dir / "wm" / "oronix-wm-niri" / "oronix_wm_niri.c"
            wm_c.write_bytes(wm_c.read_bytes() + b"\n/* sync test niri */\n")

            json_out = tmp_path / "report.json"
            rc = sut.main(
                [
                    "--repo-root",
                    str(repo_root),
                    "--usbbridge-dir",
                    str(usbbridge_dir),
                    "--usbbridge-tag",
                    "v1.1.0",
                    "--oronix-dir",
                    str(oronix_dir),
                    "--oronix-tag",
                    "v0.5.11",
                    "--json-out",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertTrue(report["changed"])
            self.assertFalse(report["check_only"])
            self.assertIn("usb-tools v1.1.0", report["pr_title"])
            self.assertIn("wm-niri v0.5.11", report["pr_title"])
            self.assertIn("pkgs/usb-tools/src/oronix-usb.c", report["pr_body"])
            self.assertIn("pkgs/wm-niri/oronix_wm_niri.c", report["pr_body"])

            self.assertEqual(
                report["targets"]["usb-tools"]["changed_files"],
                ["pkgs/usb-tools/src/oronix-usb.c", "pkgs/usb-tools/default.nix"],
            )
            self.assertEqual(
                report["targets"]["wm-niri"]["changed_files"],
                ["pkgs/wm-niri/oronix_wm_niri.c", "pkgs/wm-niri/default.nix"],
            )

            # Verify exact synced bytes and preserved non-allowlisted exclusion.
            self.assertEqual(
                (repo_root / "pkgs" / "usb-tools" / "src" / "oronix-usb.c").read_bytes(),
                usb_c.read_bytes(),
            )
            self.assertEqual(
                (repo_root / "pkgs" / "wm-niri" / "oronix_wm_niri.c").read_bytes(),
                wm_c.read_bytes(),
            )
            self.assertFalse((repo_root / "pkgs" / "usb-tools" / "src" / "oronix-usb").exists())
            self.assertFalse((repo_root / "pkgs" / "wm-niri" / "README.md").exists())
            self.assertFalse((repo_root / "pkgs" / "wm-niri" / "flake.nix").exists())
            self.assertFalse((repo_root / "pkgs" / "wm-niri" / ".gitignore").exists())

            # Verify both default.nix files updated & preserved.
            usb_nix = (repo_root / "pkgs" / "usb-tools" / "default.nix").read_text(encoding="utf-8")
            self.assertEqual(sut.extract_nix_version(usb_nix), "1.1.0")
            self.assertIn("# Upstream synced tag: Era-Nova/oronix-usbbridge@v1.1.0 (cli/)", usb_nix)

            wm_nix = (repo_root / "pkgs" / "wm-niri" / "default.nix").read_text(encoding="utf-8")
            self.assertEqual(sut.extract_nix_version(wm_nix), "0.5.11")
            self.assertIn("# Upstream synced tag: Era-Nova/oronix@v0.5.11 (wm/oronix-wm-niri/)", wm_nix)
            self.assertIn('pname = "oronix-wm-niri";', wm_nix)

            # Second run is strictly a no-op.
            report2 = sut.sync_upstream_tools(
                repo_root=repo_root,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag="v1.1.0",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.11",
            )
            self.assertFalse(report2["changed"])
            self.assertEqual(report2["changed_files"], [])

    def test_check_dry_run_writes_no_repo_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)
            before = _snapshot_tree(repo_root)

            (usbbridge_dir / "cli" / "Makefile").write_bytes(b"# changed makefile\n")
            (oronix_dir / "wm" / "oronix-wm-niri" / "test_niri.c").write_bytes(b"int main(void){return 0;}\n")

            json_out = tmp_path / "check-report.json"
            rc = sut.main(
                [
                    "--repo-root",
                    str(repo_root),
                    "--usbbridge-dir",
                    str(usbbridge_dir),
                    "--usbbridge-tag",
                    "v1.2.0",
                    "--oronix-dir",
                    str(oronix_dir),
                    "--oronix-tag",
                    "v0.5.12",
                    "--check",
                    "--json-out",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            report = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertTrue(report["changed"])
            self.assertTrue(report["check_only"])
            self.assertIn("pkgs/usb-tools/src/Makefile", report["targets"]["usb-tools"]["changed_files"])
            self.assertIn("pkgs/usb-tools/default.nix", report["targets"]["usb-tools"]["changed_files"])
            self.assertIn("pkgs/wm-niri/test_niri.c", report["targets"]["wm-niri"]["changed_files"])
            self.assertIn("pkgs/wm-niri/default.nix", report["targets"]["wm-niri"]["changed_files"])

            # Every single repository file must remain untouched.
            self.assertEqual(_snapshot_tree(repo_root), before)


class TestSecurityRejections(unittest.TestCase):
    def test_rejects_symlink_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)
            outside = tmp_path / "outside.txt"
            outside.write_text("secret\n", encoding="utf-8")

            target = usbbridge_dir / "cli" / "Makefile"
            target.unlink()
            os.symlink(outside, target)

            with self.assertRaisesRegex(ValueError, "symlink"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_symlink_upstream_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)
            real_cli = tmp_path / "real-cli"
            shutil.move(str(usbbridge_dir / "cli"), str(real_cli))
            os.symlink(real_cli, usbbridge_dir / "cli")

            with self.assertRaisesRegex(ValueError, "symlink"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_symlink_upstream_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)
            link_root = tmp_path / "usbbridge-link"
            os.symlink(usbbridge_dir, link_root)

            with self.assertRaisesRegex(ValueError, "symlink"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=link_root,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_symlink_destination_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(tmp_path)
            outside = tmp_path / "victim.txt"
            outside.write_text("original\n", encoding="utf-8")

            dest = repo_root / "pkgs" / "usb-tools" / "src" / "Makefile"
            dest.unlink()
            os.symlink(outside, dest)

            with self.assertRaisesRegex(ValueError, "symlink"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )
            self.assertEqual(outside.read_text(encoding="utf-8"), "original\n")

    def test_rejects_non_regular_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            makefile = usbbridge_dir / "cli" / "Makefile"
            makefile.unlink()
            makefile.mkdir()

            with self.assertRaisesRegex(ValueError, "non-regular"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_oversized_local_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            (usbbridge_dir / "cli" / "oronix-usb.c").write_bytes(b"A" * (sut.MAX_FILE_BYTES + 1))

            with self.assertRaisesRegex(ValueError, "exceeds"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_oversized_remote_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, _, _ = _create_isolated_fixture(Path(tmp))

            def fake_json(url: str) -> Any:
                return [{"tag_name": "v1.0.0", "draft": False, "prerelease": False}]

            def fake_bytes(url: str, max_bytes: int) -> bytes:
                return b"B" * (sut.MAX_FILE_BYTES + 1)

            with self.assertRaisesRegex(ValueError, "exceeds"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    fetch_json=fake_json,
                    fetch_bytes=fake_bytes,
                )

    def test_rejects_missing_allowlisted_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            (oronix_dir / "wm" / "oronix-wm-niri" / "test_niri.c").unlink()

            with self.assertRaises(FileNotFoundError):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )

    def test_rejects_path_traversal_and_unlisted_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, usbbridge_dir, _ = _create_isolated_fixture(Path(tmp))
            allowlist = sut.TARGETS_BY_NAME["usb-tools"].files
            for bad_name in ("../Makefile", "sub/Makefile", "..", "extra.c", "foo\x00bar"):
                with self.subTest(bad_name=bad_name):
                    with self.assertRaises(ValueError):
                        sut.read_local_source_file(usbbridge_dir, "cli", bad_name, allowlist=allowlist)
            for bad_subdir in ("../cli", "/cli", "cli/..", "cli//sub", "."):
                with self.subTest(bad_subdir=bad_subdir):
                    with self.assertRaises(ValueError):
                        sut.read_local_source_file(usbbridge_dir, bad_subdir, "Makefile", allowlist=allowlist)

    def test_rejects_local_dir_without_explicit_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            with self.assertRaisesRegex(ValueError, "--usbbridge-tag"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    oronix_dir=oronix_dir,
                    oronix_tag="v0.5.10",
                )
            with self.assertRaisesRegex(ValueError, "--oronix-tag"):
                sut.sync_upstream_tools(
                    repo_root=repo_root,
                    usbbridge_dir=usbbridge_dir,
                    usbbridge_tag="v1.0.0",
                    oronix_dir=oronix_dir,
                )


class TestMockedGitHubMode(unittest.TestCase):
    def test_github_mode_queries_expected_urls_and_updates_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            updated_usb_c = (usbbridge_dir / "cli" / "oronix-usb.c").read_bytes() + b"\n// gh v1.4.0\n"

            seen_json_urls: list[str] = []
            seen_raw_urls: list[str] = []

            def fake_json(url: str) -> Any:
                seen_json_urls.append(url)
                if "oronix-usbbridge" in url:
                    return [
                        {"tag_name": "v1.5.0-rc1", "draft": False, "prerelease": True},
                        {"tag_name": "v2.0.0", "draft": True, "prerelease": False},
                        {"tag_name": "v1.4.0", "draft": False, "prerelease": False},
                        {"tag_name": "v1.0.0", "draft": False, "prerelease": False},
                    ]
                if "Era-Nova/oronix/" in url:
                    return [
                        {"tag_name": "v0.5.11-rc1", "draft": False, "prerelease": True},
                        {"tag_name": "v0.5.10", "draft": False, "prerelease": False},
                    ]
                raise AssertionError(f"Unexpected JSON URL: {url}")

            def fake_bytes(url: str, max_bytes: int) -> bytes:
                self.assertEqual(max_bytes, sut.MAX_FILE_BYTES)
                seen_raw_urls.append(url)
                if url == "https://raw.githubusercontent.com/Era-Nova/oronix-usbbridge/v1.4.0/cli/oronix-usb.c":
                    return updated_usb_c
                prefix_usb = "https://raw.githubusercontent.com/Era-Nova/oronix-usbbridge/v1.4.0/cli/"
                if url.startswith(prefix_usb):
                    fname = url[len(prefix_usb):]
                    return (usbbridge_dir / "cli" / fname).read_bytes()
                prefix_wm = "https://raw.githubusercontent.com/Era-Nova/oronix/v0.5.10/wm/oronix-wm-niri/"
                if url.startswith(prefix_wm):
                    fname = url[len(prefix_wm):]
                    return (oronix_dir / "wm" / "oronix-wm-niri" / fname).read_bytes()
                raise AssertionError(f"Unexpected raw URL: {url}")

            report = sut.sync_upstream_tools(
                repo_root=repo_root,
                fetch_json=fake_json,
                fetch_bytes=fake_bytes,
            )

            self.assertEqual(
                seen_json_urls,
                [
                    "https://api.github.com/repos/Era-Nova/oronix-usbbridge/releases?per_page=100",
                    "https://api.github.com/repos/Era-Nova/oronix/releases?per_page=100",
                ],
            )
            self.assertEqual(len(seen_raw_urls), 8 + 6)
            self.assertTrue(report["changed"])
            self.assertTrue(report["targets"]["usb-tools"]["changed"])
            self.assertEqual(report["targets"]["usb-tools"]["tag"], "v1.4.0")
            self.assertFalse(report["targets"]["wm-niri"]["changed"])
            self.assertEqual(report["targets"]["wm-niri"]["tag"], "v0.5.10")
            self.assertEqual(
                (repo_root / "pkgs" / "usb-tools" / "src" / "oronix-usb.c").read_bytes(),
                updated_usb_c,
            )

            # Re-run against the same mocked GitHub state is a no-op.
            report2 = sut.sync_upstream_tools(
                repo_root=repo_root,
                fetch_json=fake_json,
                fetch_bytes=fake_bytes,
            )
            self.assertFalse(report2["changed"])


class TestLiveRepoStateAndWorkflow(unittest.TestCase):
    def test_live_vendored_trees_match_allowlists_and_limits(self) -> None:
        usb_src = REPO_ROOT / "pkgs" / "usb-tools" / "src"
        usb_expected = sorted(sut.TARGETS_BY_NAME["usb-tools"].files)
        self.assertEqual(sorted(p.name for p in usb_src.iterdir()), usb_expected)
        for name in usb_expected:
            path = usb_src / name
            st = os.lstat(path)
            self.assertTrue(stat.S_ISREG(st.st_mode), f"Non-regular file: {path}")
            self.assertFalse(stat.S_ISLNK(st.st_mode), f"Unexpected symlink: {path}")
            self.assertGreater(st.st_size, 0)
            self.assertLessEqual(st.st_size, sut.MAX_FILE_BYTES)

        wm_dir = REPO_ROOT / "pkgs" / "wm-niri"
        wm_expected = sorted((*sut.TARGETS_BY_NAME["wm-niri"].files, "default.nix"))
        self.assertEqual(sorted(p.name for p in wm_dir.iterdir()), wm_expected)
        for name in wm_expected:
            path = wm_dir / name
            st = os.lstat(path)
            self.assertTrue(stat.S_ISREG(st.st_mode), f"Non-regular file: {path}")
            self.assertFalse(stat.S_ISLNK(st.st_mode), f"Unexpected symlink: {path}")
            self.assertGreater(st.st_size, 0)
            self.assertLessEqual(st.st_size, sut.MAX_FILE_BYTES)

    def test_live_check_against_current_vendored_snapshot_is_noop(self) -> None:
        usb_ver = sut.extract_nix_version(
            (REPO_ROOT / "pkgs" / "usb-tools" / "default.nix").read_text(encoding="utf-8")
        )
        with tempfile.TemporaryDirectory() as tmp:
            _, usbbridge_dir, oronix_dir = _create_isolated_fixture(Path(tmp))
            report = sut.sync_upstream_tools(
                repo_root=REPO_ROOT,
                usbbridge_dir=usbbridge_dir,
                usbbridge_tag=f"v{usb_ver}",
                oronix_dir=oronix_dir,
                oronix_tag="v0.5.10",
                check_only=True,
            )
            self.assertFalse(report["changed"])
            self.assertEqual(report["changed_files"], [])

    def test_sync_workflow_contract(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "sync-upstream-tools.yml"
        self.assertTrue(wf_path.is_file(), f"Missing {wf_path}")
        text = wf_path.read_text(encoding="utf-8")
        for required in (
            'cron: "0 5 * * *"',
            "workflow_dispatch:",
            "group: sync-upstream-tools",
            "cancel-in-progress: false",
            "contents: write",
            "pull-requests: write",
            "python3 scripts/sync_upstream_tools.py --json-out /tmp/sync-report.json",
            "PYTHONPATH=pkgs/doctor/src python3 -m unittest discover -s tests -v",
            "python3 scripts/check_catalog_flake.py",
            "python3 scripts/generate_store_index.py --check",
            "nix flake check",
            "chore/sync-upstream-tools",
            '"gh",\n                      "pr",\n                      "create",',
            '"gh",\n                      "pr",\n                      "edit",',
        ):
            self.assertIn(required, text)
        self.assertNotIn("refs/heads/master", text)


if __name__ == "__main__":
    unittest.main()
