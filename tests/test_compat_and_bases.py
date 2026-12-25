#!/usr/bin/env python3
"""Unit tests for compat/app-recipes.json, legacyPackages.bases metadata, and templates baseProfile validators."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_catalog_flake as ccf  # noqa: E402


class TestCompatAppRecipes(unittest.TestCase):
    def _write_compat(self, tmpdir: Path, payload: object) -> Path:
        path = tmpdir / "app-recipes.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _valid_payload(self) -> dict:
        return json.loads((REPO_ROOT / "compat" / "app-recipes.json").read_text(encoding="utf-8"))

    def test_live_compat_app_recipes_passes_validation(self) -> None:
        path = REPO_ROOT / "compat" / "app-recipes.json"
        errors, count = ccf.validate_app_recipes(path)
        self.assertEqual(errors, [])
        self.assertGreater(count, 0)

        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schemaVersion"], 1)
        self.assertEqual(set(data["recipes"].keys()), set(ccf.VALID_RECIPE_KEYS))
        self.assertEqual(data["paseoApps"], ["paseo", "paseo-desktop"])
        self.assertEqual(
            data["appEnvDefaults"],
            {
                "mscore": {"MU_QT_QPA_PLATFORM": "wayland;xcb"},
                "wordcraft": {"WORDCRAFT_WAYLAND": "1"},
            },
        )
        # VS Code family is a subset of Electron apps.
        self.assertTrue(set(data["recipes"]["vscode"]).issubset(set(data["recipes"]["electron"])))

    def test_rejects_invalid_schema_version_and_unknown_top_level_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = self._valid_payload()
            for bad_ver in (2, True, "1", None):
                payload = copy.deepcopy(base)
                payload["schemaVersion"] = bad_ver
                errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), payload))
                self.assertTrue(any("schemaVersion" in e for e in errors), f"expected error for {bad_ver!r}")

            payload = copy.deepcopy(base)
            payload["unexpectedField"] = True
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), payload))
            self.assertTrue(any("unknown top-level keys" in e for e in errors))

    def test_rejects_bad_recipe_keys_and_non_lowercase_or_duplicate_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = self._valid_payload()

            missing = copy.deepcopy(base)
            del missing["recipes"]["wine"]
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), missing))
            self.assertTrue(any("missing keys" in e for e in errors))

            extra = copy.deepcopy(base)
            extra["recipes"]["unknown"] = ["foo"]
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), extra))
            self.assertTrue(any("unknown keys" in e for e in errors))

            uppercase = copy.deepcopy(base)
            uppercase["recipes"]["firefox"].append("Firefox")
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), uppercase))
            self.assertTrue(any("lowercase" in e for e in errors))

            empty_str = copy.deepcopy(base)
            empty_str["recipes"]["zed"].append("")
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), empty_str))
            self.assertTrue(any("lowercase" in e for e in errors))

            dup = copy.deepcopy(base)
            dup["recipes"]["x11"].append("wps")
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), dup))
            self.assertTrue(any("duplicate" in e for e in errors))

            paseo_dup = copy.deepcopy(base)
            paseo_dup["paseoApps"] = ["paseo", "paseo"]
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), paseo_dup))
            self.assertTrue(any("paseoApps" in e and "duplicate" in e for e in errors))

    def test_app_env_defaults_denylist_rejects_all_forbidden_vars(self) -> None:
        denied_vars = sorted(ccf.APP_ENV_DENYLIST) + [
            "ORONIX_CONFIG_DIR",
            "ORONIX_NO_SANDBOX",
            "ORONIX_ENABLE_VGBM",
        ]
        with tempfile.TemporaryDirectory() as td:
            base = self._valid_payload()
            for var in denied_vars:
                payload = copy.deepcopy(base)
                payload["appEnvDefaults"] = {"demo-app": {var: "1"}}
                errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), payload))
                self.assertTrue(
                    any("denied env key" in e and var in e for e in errors),
                    f"expected denylist rejection for {var!r}, got {errors!r}",
                )

    def test_app_env_defaults_accepts_safe_vars_and_rejects_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = self._valid_payload()

            safe = copy.deepcopy(base)
            safe["appEnvDefaults"] = {"firefox": {"MOZ_WEBRENDER": "1", "MOZ_ENABLE_WAYLAND": "1"}}
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), safe))
            self.assertEqual(errors, [])

            bad_val = copy.deepcopy(base)
            bad_val["appEnvDefaults"] = {"firefox": {"MOZ_WEBRENDER": "1\nexport PWN=1"}}
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), bad_val))
            self.assertTrue(any("single-line string" in e for e in errors))

            bad_key = copy.deepcopy(base)
            bad_key["appEnvDefaults"] = {"firefox": {"123BAD": "1"}}
            errors, _ = ccf.validate_app_recipes(self._write_compat(Path(td), bad_key))
            self.assertTrue(any("invalid env key" in e for e in errors))


class TestBasesAndTemplatesValidators(unittest.TestCase):
    def _valid_bases(self) -> dict:
        return {
            sys_name: copy.deepcopy(ccf.EXPECTED_BASE_PROFILES)
            for sys_name in sorted(ccf.VALID_SYSTEMS)
        }

    def test_validate_bases_metadata_accepts_valid_contract(self) -> None:
        errors, verified = ccf.validate_bases_metadata(self._valid_bases())
        self.assertEqual(errors, [])
        self.assertEqual(verified, 4)

    def test_validate_bases_metadata_catches_wrong_names_and_cli_leaks(self) -> None:
        bad_name = self._valid_bases()
        bad_name["aarch64-linux"]["desktop"]["runtime"] = "oronix-runtime"
        errors, _ = ccf.validate_bases_metadata(bad_name)
        self.assertTrue(any("oronix-runtime-desktop" in e for e in errors))

        cli_leak = self._valid_bases()
        cli_leak["x86_64-linux"]["cli"]["fonts-conf"] = "oronix-fonts.conf"
        errors, _ = ccf.validate_bases_metadata(cli_leak)
        self.assertTrue(any("unexpected outputs" in e and "fonts-conf" in e for e in errors))

        missing_sys = self._valid_bases()
        del missing_sys["aarch64-linux"]
        errors, _ = ccf.validate_bases_metadata(missing_sys)
        self.assertTrue(any("aarch64-linux" in e for e in errors))

    def test_validate_templates_requires_valid_base_profile(self) -> None:
        templates = json.loads((REPO_ROOT / "templates" / "index.json").read_text(encoding="utf-8"))
        all_attrs = {p["flakeAttr"] for p in templates["presets"] if p.get("flakeAttr")}
        errors, count = ccf.validate_templates(templates, all_attrs, all_attrs)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(count, 9)

        bad_profile = copy.deepcopy(templates)
        bad_profile["presets"][0]["baseProfile"] = "minimal"
        errors, _ = ccf.validate_templates(bad_profile, all_attrs, all_attrs)
        self.assertTrue(any("baseProfile" in e for e in errors))

        missing_profile = copy.deepcopy(templates)
        del missing_profile["presets"][-1]["baseProfile"]
        errors, _ = ccf.validate_templates(missing_profile, all_attrs, all_attrs)
        self.assertTrue(any("baseProfile" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
