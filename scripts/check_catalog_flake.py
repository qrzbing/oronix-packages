#!/usr/bin/env python3
"""Cross-validate drivers/drivers.json and templates/index.json against `nix flake show --all-systems --json`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    drivers = json.loads((REPO_ROOT / "drivers" / "drivers.json").read_text(encoding="utf-8"))
    templates = json.loads((REPO_ROOT / "templates" / "index.json").read_text(encoding="utf-8"))

    proc = subprocess.run(
        ["nix", "flake", "show", "--all-systems", "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return proc.returncode

    flake_info = json.loads(proc.stdout)
    packages_by_sys = flake_info.get("packages", {})
    arm64_pkgs = set(packages_by_sys.get("aarch64-linux", {}).keys())
    x64_pkgs = set(packages_by_sys.get("x86_64-linux", {}).keys())

    errors: list[str] = []

    # 1. Verify every variant in drivers/drivers.json has matching aarch64-linux flake attrs.
    for variant, entry in drivers.get("latest", {}).items():
        if entry.get("guest") is None:
            continue
        for key in ("flakeAttr", "openglDriverAttr"):
            attr = entry.get(key, "")
            if attr not in arm64_pkgs:
                errors.append(
                    f"drivers.json latest[{variant!r}].{key}={attr!r} missing from packages.aarch64-linux"
                )

    for variant, meta in drivers.get("variants", {}).items():
        if variant not in drivers.get("latest", {}) or drivers["latest"][variant].get("guest") is None:
            continue
        for key in ("flakeAttr", "openglDriverAttr"):
            attr = meta.get(key, "")
            if attr not in arm64_pkgs:
                errors.append(
                    f"drivers.json variants[{variant!r}].{key}={attr!r} missing from packages.aarch64-linux"
                )

    # 2. Verify every preset in templates/index.json has valid bilingual fields, thin customApps, and exported flake attrs.
    if templates.get("schemaVersion") != 1:
        errors.append(f"templates/index.json unexpected schemaVersion: {templates.get('schemaVersion')!r}")

    presets = templates.get("presets", [])
    if len(presets) != 7:
        errors.append(f"Expected 7 official presets in templates/index.json, found {len(presets)}")

    seen_ids: set[str] = set()
    for preset in presets:
        pid = preset.get("id", "")
        if not pid or pid in seen_ids:
            errors.append(f"Duplicate or empty preset id: {pid!r}")
        seen_ids.add(pid)

        for field in ("name", "description"):
            loc = preset.get(field, {})
            for lang in ("en", "zh-CN"):
                if not isinstance(loc, dict) or not str(loc.get(lang, "")).strip():
                    errors.append(f"Preset {pid!r} missing {field}.{lang}")

        systems = preset.get("systems", [])
        if not systems:
            errors.append(f"Preset {pid!r} has empty systems list")

        flake_attr = preset.get("flakeAttr", "")
        if flake_attr:
            for sys_name in systems:
                sys_pkgs = arm64_pkgs if sys_name == "aarch64-linux" else x64_pkgs
                if flake_attr not in sys_pkgs:
                    errors.append(
                        f"Preset {pid!r} flakeAttr={flake_attr!r} missing from packages.{sys_name}"
                    )

        for pkg in preset.get("packages", []):
            if pkg.get("sourceId") == "oronix-packages":
                attr = pkg.get("attr", "")
                pkg_systems = pkg.get("systems") or systems
                for sys_name in pkg_systems:
                    sys_pkgs = arm64_pkgs if sys_name == "aarch64-linux" else x64_pkgs
                    if attr not in sys_pkgs:
                        errors.append(
                            f"Preset {pid!r} package attr={attr!r} missing from packages.{sys_name}"
                        )

        for app in preset.get("customApps", []):
            exec_cmd = str(app.get("exec", ""))
            if "\n" in exec_cmd or "sh -c" in exec_cmd:
                errors.append(
                    f"Preset {pid!r} customApp {app.get('key')!r} must use a thin CLI command, got: {exec_cmd!r}"
                )

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"Cross-validation OK: {len(drivers.get('latest', {}))} Turnip variants, "
        f"{len(presets)} official presets, "
        f"{len(arm64_pkgs)} aarch64-linux packages, {len(x64_pkgs)} x86_64-linux packages."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
