#!/usr/bin/env python3
"""Cross-validate drivers/drivers.json, templates/index.json, store/index.json, and store/featured.json against `nix flake show --all-systems --json`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_SIZE_TIERS = {"light", "medium", "large"}
VALID_SYSTEMS = {"aarch64-linux", "x86_64-linux"}
VALID_SOURCE_IDS = {"nixos-unstable", "oronix-packages", "qrzbing-nur-packages"}
EXPECTED_FEATURED_CATEGORIES = ["recommended", "office", "dev", "creative", "tools", "oronix"]
MAX_STORE_INDEX_BYTES = 15 * 1024


def is_valid_attr(attr: str) -> bool:
    if not attr or len(attr) > 256:
        return False
    return not any(ord(c) <= 0x20 or ord(c) == 0x7F or c in "#^" for c in attr)


def validate_store_index(
    store_index_path: Path,
    arm64_pkgs: set[str],
    x64_pkgs: set[str],
) -> tuple[list[str], int]:
    errors: list[str] = []
    if not store_index_path.is_file():
        return [f"Missing {store_index_path.relative_to(REPO_ROOT)}"], 0

    raw_bytes = store_index_path.read_bytes()
    if len(raw_bytes) >= MAX_STORE_INDEX_BYTES:
        errors.append(
            f"store/index.json is {len(raw_bytes)} bytes (must be < {MAX_STORE_INDEX_BYTES})"
        )

    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"store/index.json invalid JSON: {exc}"], 0

    if not isinstance(data, dict):
        return ["store/index.json root must be a JSON object"], 0

    expected_keys = {f"packages.aarch64-linux.{a}" for a in arm64_pkgs} | {
        f"packages.x86_64-linux.{a}" for a in x64_pkgs
    }
    actual_keys = set(data.keys())

    missing = sorted(expected_keys - actual_keys)
    extra = sorted(actual_keys - expected_keys)
    for k in missing:
        errors.append(f"store/index.json missing exported flake package key: {k!r}")
    for k in extra:
        errors.append(f"store/index.json has stale/unexpected key not in flake: {k!r}")

    for key, entry in data.items():
        if not isinstance(entry, dict):
            errors.append(f"store/index.json[{key!r}] must be an object")
            continue
        parts = key.split(".", 2)
        if len(parts) != 3 or parts[0] != "packages" or parts[1] not in VALID_SYSTEMS:
            errors.append(f"store/index.json key has invalid prefix: {key!r}")
            continue
        sys_name = parts[1]

        pname = entry.get("pname")
        version = entry.get("version")
        desc = entry.get("description")
        meta = entry.get("meta")
        if not isinstance(pname, str) or not pname.strip():
            errors.append(f"store/index.json[{key!r}] missing non-empty string pname")
        if not isinstance(version, str):
            errors.append(f"store/index.json[{key!r}] version must be a string")
        if not isinstance(desc, str):
            errors.append(f"store/index.json[{key!r}] description must be a string")
        if not isinstance(meta, dict):
            errors.append(f"store/index.json[{key!r}] meta must be an object")
            continue
        if not isinstance(meta.get("description"), str):
            errors.append(f"store/index.json[{key!r}].meta.description must be a string")
        if not isinstance(meta.get("unfree"), bool):
            errors.append(f"store/index.json[{key!r}].meta.unfree must be a bool")
        if not isinstance(meta.get("broken"), bool):
            errors.append(f"store/index.json[{key!r}].meta.broken must be a bool")
        platforms = meta.get("platforms")
        if not isinstance(platforms, list) or not platforms or sys_name not in platforms:
            errors.append(
                f"store/index.json[{key!r}].meta.platforms must be a non-empty list containing {sys_name!r}"
            )
        elif any(p not in VALID_SYSTEMS for p in platforms):
            errors.append(f"store/index.json[{key!r}].meta.platforms has invalid system: {platforms!r}")

    return errors, len(data)


def validate_featured(
    featured_path: Path,
    arm64_pkgs: set[str],
    x64_pkgs: set[str],
) -> tuple[list[str], int]:
    errors: list[str] = []
    if not featured_path.is_file():
        return [f"Missing {featured_path.relative_to(REPO_ROOT)}"], 0

    try:
        data: Any = json.loads(featured_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"store/featured.json invalid JSON: {exc}"], 0

    if not isinstance(data, dict):
        return ["store/featured.json root must be a JSON object"], 0

    if data.get("schemaVersion") != 1:
        errors.append(f"store/featured.json unexpected schemaVersion: {data.get('schemaVersion')!r}")

    categories = data.get("categories")
    if not isinstance(categories, list):
        errors.append("store/featured.json categories must be a list")
        cat_ids: list[str] = []
    else:
        cat_ids = []
        for cat in categories:
            if not isinstance(cat, dict):
                errors.append("store/featured.json category entry must be an object")
                continue
            cid = cat.get("id", "")
            cat_ids.append(cid)
            loc = cat.get("name")
            for lang in ("en", "zh-CN"):
                if not isinstance(loc, dict) or not str(loc.get(lang, "")).strip():
                    errors.append(f"store/featured.json category {cid!r} missing name.{lang}")
        if cat_ids != EXPECTED_FEATURED_CATEGORIES:
            errors.append(
                f"store/featured.json categories {cat_ids!r} != expected {EXPECTED_FEATURED_CATEGORIES!r}"
            )

    valid_cat_set = set(cat_ids)
    items = data.get("items")
    if not isinstance(items, list) or not items:
        errors.append("store/featured.json items must be a non-empty list")
        return errors, 0

    seen_keys: set[tuple[str, str]] = set()
    used_cats: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"store/featured.json items[{idx}] must be an object")
            continue

        source_id = item.get("sourceId", "")
        attr = item.get("attr", "")
        pname = item.get("pname", "")
        label = f"{source_id}:{attr}"

        if source_id not in VALID_SOURCE_IDS:
            errors.append(f"store/featured.json item {label!r} has invalid sourceId {source_id!r}")
        if not isinstance(attr, str) or not is_valid_attr(attr):
            errors.append(f"store/featured.json item {label!r} has invalid attr {attr!r}")
        if not isinstance(pname, str) or not pname.strip():
            errors.append(f"store/featured.json item {label!r} missing non-empty pname")

        pair = (source_id, attr)
        if pair in seen_keys:
            errors.append(f"store/featured.json duplicate item {label!r}")
        seen_keys.add(pair)

        for field in ("name", "description"):
            loc = item.get(field)
            for lang in ("en", "zh-CN"):
                if not isinstance(loc, dict) or not str(loc.get(lang, "")).strip():
                    errors.append(f"store/featured.json item {label!r} missing {field}.{lang}")

        item_cats = item.get("categories")
        if not isinstance(item_cats, list) or not item_cats:
            errors.append(f"store/featured.json item {label!r} must have non-empty categories list")
        else:
            for cid in item_cats:
                if cid not in valid_cat_set:
                    errors.append(f"store/featured.json item {label!r} references unknown category {cid!r}")
                used_cats.add(cid)

        if not isinstance(item.get("unfree"), bool):
            errors.append(f"store/featured.json item {label!r} unfree must be a bool")

        systems = item.get("systems")
        if not isinstance(systems, list) or not systems or any(s not in VALID_SYSTEMS for s in systems):
            errors.append(f"store/featured.json item {label!r} has invalid systems {systems!r}")
            systems = []

        tags = item.get("tags")
        if not isinstance(tags, list) or not tags or any(not isinstance(t, str) or not t.strip() for t in tags):
            errors.append(f"store/featured.json item {label!r} must have non-empty string tags list")

        if source_id == "oronix-packages":
            for sys_name in systems:
                sys_pkgs = arm64_pkgs if sys_name == "aarch64-linux" else x64_pkgs
                if attr not in sys_pkgs:
                    errors.append(
                        f"store/featured.json oronix-packages attr={attr!r} missing from packages.{sys_name}"
                    )

    for cid in EXPECTED_FEATURED_CATEGORIES:
        if cid not in used_cats:
            errors.append(f"store/featured.json category {cid!r} has no items")

    return errors, len(items)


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

    # 2. Verify every preset in templates/index.json has valid bilingual fields, sizeTier, thin customApps, and exported flake attrs.
    if templates.get("schemaVersion") != 1:
        errors.append(f"templates/index.json unexpected schemaVersion: {templates.get('schemaVersion')!r}")

    presets = templates.get("presets", [])
    if len(presets) != 8:
        errors.append(f"Expected 8 official presets in templates/index.json, found {len(presets)}")
    elif presets[0].get("id") != "starter-desktop":
        errors.append(
            f"Expected starter-desktop as presets[0] in templates/index.json, found {presets[0].get('id')!r}"
        )

    seen_ids: set[str] = set()
    for preset in presets:
        pid = preset.get("id", "")
        if not pid or pid in seen_ids:
            errors.append(f"Duplicate or empty preset id: {pid!r}")
        seen_ids.add(pid)

        size_tier = preset.get("sizeTier")
        if size_tier not in VALID_SIZE_TIERS:
            errors.append(f"Preset {pid!r} has invalid or missing sizeTier: {size_tier!r}")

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

    # 3. Verify store/index.json matches exported flake packages and trimPackagesJson schema.
    idx_errors, idx_count = validate_store_index(REPO_ROOT / "store" / "index.json", arm64_pkgs, x64_pkgs)
    errors.extend(idx_errors)

    # 4. Verify store/featured.json schema and oronix-packages flake cross-references.
    feat_errors, feat_count = validate_featured(REPO_ROOT / "store" / "featured.json", arm64_pkgs, x64_pkgs)
    errors.extend(feat_errors)

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"Cross-validation OK: {len(drivers.get('latest', {}))} Turnip variants, "
        f"{len(presets)} official presets, "
        f"{len(arm64_pkgs)} aarch64-linux packages, {len(x64_pkgs)} x86_64-linux packages, "
        f"{idx_count} store/index.json entries, {feat_count} store/featured.json items."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
