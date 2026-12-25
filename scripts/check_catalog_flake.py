#!/usr/bin/env python3
"""Cross-validate drivers/drivers.json, templates/index.json, compat/app-recipes.json, store/index.json, store/featured.json, and legacyPackages.bases against Nix flake evaluation."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VALID_SIZE_TIERS = {"light", "medium", "large"}
VALID_BASE_PROFILES = {"desktop", "cli"}
VALID_SYSTEMS = {"aarch64-linux", "x86_64-linux"}
VALID_SOURCE_IDS = {"nixos-unstable", "oronix-packages", "qrzbing-nur-packages"}
EXPECTED_FEATURED_CATEGORIES = ["recommended", "office", "dev", "creative", "tools", "oronix"]
VALID_RECIPE_KEYS = frozenset({"firefox", "electron", "vscode", "zed", "x11", "wine"})
APP_ENV_DENYLIST = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_AUDIT",
    "LD_DEBUG",
    "PATH",
    "IFS",
    "SHELL",
    "ENV",
    "BASH_ENV",
    "PROMPT_COMMAND",
    "ZDOTDIR",
    "HOME",
    "USER",
    "NIX_CONF_DIR",
    "NIX_CONFIG",
    "NIX_USER_CONF_FILES",
    "ELECTRON_RUN_AS_NODE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "VK_DRIVER_FILES",
    "VK_ICD_FILENAMES",
})
EXPECTED_BASE_PROFILES: dict[str, dict[str, str]] = {
    "desktop": {
        "runtime": "oronix-runtime-desktop",
        "config": "oronix-config-desktop",
        "fonts-conf": "oronix-fonts.conf",
        "opengl-driver": "oronix-opengl-driver",
    },
    "cli": {
        "runtime": "oronix-runtime-cli",
        "config": "oronix-config-cli",
    },
}
MAX_STORE_INDEX_BYTES = 32 * 1024


def is_valid_attr(attr: str) -> bool:
    if not attr or len(attr) > 256:
        return False
    return not any(ord(c) <= 0x20 or ord(c) == 0x7F or c in "#^" for c in attr)


def is_valid_compat_token(token: Any) -> bool:
    if not isinstance(token, str) or not token:
        return False
    if token != token.strip() or token != token.lower():
        return False
    return not any(ord(c) <= 0x20 or ord(c) == 0x7F for c in token)


def is_denied_app_env_key(key: str) -> bool:
    return key in APP_ENV_DENYLIST or key.startswith("ORONIX_")


def validate_app_recipes(compat_path: Path) -> tuple[list[str], int]:
    """Validate compat/app-recipes.json schema, tokens, and appEnvDefaults security denylist."""
    if not compat_path.is_file():
        return [f"Missing {compat_path}"], 0

    try:
        data: Any = json.loads(compat_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"compat/app-recipes.json invalid JSON: {exc}"], 0

    if not isinstance(data, dict):
        return ["compat/app-recipes.json root must be a JSON object"], 0

    errors: list[str] = []
    allowed_top = {"schemaVersion", "recipes", "paseoApps", "appEnvDefaults"}
    extra_top = sorted(set(data.keys()) - allowed_top)
    if extra_top:
        errors.append(f"compat/app-recipes.json has unknown top-level keys: {extra_top!r}")

    schema_ver = data.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        errors.append(f"compat/app-recipes.json unexpected schemaVersion: {schema_ver!r}")

    total_entries = 0
    recipes = data.get("recipes")
    if not isinstance(recipes, dict):
        errors.append("compat/app-recipes.json recipes must be an object")
    else:
        actual_keys = set(recipes.keys())
        missing_keys = sorted(VALID_RECIPE_KEYS - actual_keys)
        unknown_keys = sorted(actual_keys - VALID_RECIPE_KEYS)
        if missing_keys:
            errors.append(f"compat/app-recipes.json recipes missing keys: {missing_keys!r}")
        if unknown_keys:
            errors.append(f"compat/app-recipes.json recipes has unknown keys: {unknown_keys!r}")

        for rk, entries in recipes.items():
            if rk not in VALID_RECIPE_KEYS:
                continue
            if not isinstance(entries, list) or not entries:
                errors.append(f"compat/app-recipes.json recipes.{rk} must be a non-empty list")
                continue
            seen: set[str] = set()
            for idx, item in enumerate(entries):
                if not is_valid_compat_token(item):
                    errors.append(
                        f"compat/app-recipes.json recipes.{rk}[{idx}] must be a non-empty lowercase token without whitespace, got {item!r}"
                    )
                    continue
                if item in seen:
                    errors.append(f"compat/app-recipes.json recipes.{rk} has duplicate entry {item!r}")
                    continue
                seen.add(item)
                total_entries += 1

    paseo_apps = data.get("paseoApps")
    if not isinstance(paseo_apps, list) or not paseo_apps:
        errors.append("compat/app-recipes.json paseoApps must be a non-empty list")
    else:
        seen_paseo: set[str] = set()
        for idx, item in enumerate(paseo_apps):
            if not is_valid_compat_token(item):
                errors.append(
                    f"compat/app-recipes.json paseoApps[{idx}] must be a non-empty lowercase token without whitespace, got {item!r}"
                )
                continue
            if item in seen_paseo:
                errors.append(f"compat/app-recipes.json paseoApps has duplicate entry {item!r}")
                continue
            seen_paseo.add(item)

    env_defaults = data.get("appEnvDefaults")
    if not isinstance(env_defaults, dict):
        errors.append("compat/app-recipes.json appEnvDefaults must be an object")
    else:
        for app_id, env_map in env_defaults.items():
            if not is_valid_compat_token(app_id):
                errors.append(
                    f"compat/app-recipes.json appEnvDefaults key {app_id!r} must be a non-empty lowercase token without whitespace"
                )
            if not isinstance(env_map, dict):
                errors.append(f"compat/app-recipes.json appEnvDefaults[{app_id!r}] must be an object")
                continue
            for env_k, env_v in env_map.items():
                if not isinstance(env_k, str) or not ENV_KEY_RE.match(env_k):
                    errors.append(
                        f"compat/app-recipes.json appEnvDefaults[{app_id!r}] has invalid env key {env_k!r}"
                    )
                    continue
                if is_denied_app_env_key(env_k):
                    errors.append(
                        f"compat/app-recipes.json appEnvDefaults[{app_id!r}] sets denied env key {env_k!r}"
                    )
                if not isinstance(env_v, str) or any(ch in env_v for ch in ("\x00", "\r", "\n")):
                    errors.append(
                        f"compat/app-recipes.json appEnvDefaults[{app_id!r}][{env_k!r}] must be a single-line string without NUL"
                    )

    return errors, total_entries


def eval_flake_bases(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Evaluate legacyPackages.<system>.bases.{desktop,cli} derivation names via Nix."""
    resolved = repo_root.resolve()
    flake_uri = f"path:{resolved}"
    systems_nix = " ".join(f'"{s}"' for s in sorted(VALID_SYSTEMS))
    expr = f"""
let
  flake = builtins.getFlake {json.dumps(flake_uri)};
  systems = [ {systems_nix} ];
  evalProfile = prof:
    if builtins.isAttrs prof then
      builtins.listToAttrs (map (k: {{
        name = k;
        value = prof.${{k}}.name or null;
      }}) (builtins.attrNames prof))
    else
      null;
  evalSystem = sys:
    let
      bases = (flake.legacyPackages.${{sys}} or {{ }}).bases or null;
    in
    if builtins.isAttrs bases then
      builtins.listToAttrs (map (p: {{
        name = p;
        value = evalProfile bases.${{p}};
      }}) (builtins.attrNames bases))
    else
      null;
in
builtins.listToAttrs (map (s: {{ name = s; value = evalSystem s; }}) systems)
"""
    proc = subprocess.run(
        ["nix", "eval", "--impure", "--json", "--expr", expr],
        cwd=resolved,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"nix eval bases failed:\n{proc.stderr.strip()}")
    return json.loads(proc.stdout)


def validate_bases_metadata(bases_by_sys: Any) -> tuple[list[str], int]:
    """Validate exported legacyPackages.<system>.bases.{desktop,cli} structure and derivation names."""
    errors: list[str] = []
    if not isinstance(bases_by_sys, dict):
        return ["legacyPackages bases evaluation result must be an object"], 0

    verified = 0
    for sys_name in sorted(VALID_SYSTEMS):
        sys_bases = bases_by_sys.get(sys_name)
        if not isinstance(sys_bases, dict):
            errors.append(f"legacyPackages.{sys_name}.bases is missing or not an attrset")
            continue

        for prof_name, expected_drvs in EXPECTED_BASE_PROFILES.items():
            prof = sys_bases.get(prof_name)
            if not isinstance(prof, dict):
                errors.append(f"legacyPackages.{sys_name}.bases.{prof_name} is missing or not an attrset")
                continue
            actual_keys = set(prof.keys())
            expected_keys = set(expected_drvs.keys())
            missing_attrs = sorted(expected_keys - actual_keys)
            extra_attrs = sorted(actual_keys - expected_keys)
            if missing_attrs:
                errors.append(
                    f"legacyPackages.{sys_name}.bases.{prof_name} missing outputs: {missing_attrs!r}"
                )
            if extra_attrs:
                errors.append(
                    f"legacyPackages.{sys_name}.bases.{prof_name} has unexpected outputs: {extra_attrs!r}"
                )
            for attr_name, expected_drv_name in expected_drvs.items():
                if attr_name not in prof:
                    continue
                actual_drv_name = prof.get(attr_name)
                if actual_drv_name != expected_drv_name:
                    errors.append(
                        f"legacyPackages.{sys_name}.bases.{prof_name}.{attr_name}.name "
                        f"({actual_drv_name!r}) != expected {expected_drv_name!r}"
                    )
            verified += 1

    return errors, verified


def validate_templates(
    templates: Any,
    arm64_pkgs: set[str],
    x64_pkgs: set[str],
) -> tuple[list[str], int]:
    """Validate templates/index.json schema, baseProfile, bilingual fields, and flake cross-references."""
    errors: list[str] = []
    if not isinstance(templates, dict):
        return ["templates/index.json root must be a JSON object"], 0

    schema_ver = templates.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        errors.append(f"templates/index.json unexpected schemaVersion: {schema_ver!r}")

    presets = templates.get("presets", [])
    if not isinstance(presets, list) or len(presets) < 10:
        errors.append(
            f"Expected at least 10 official presets in templates/index.json, found {len(presets) if isinstance(presets, list) else type(presets).__name__}"
        )
        if not isinstance(presets, list):
            return errors, 0
    elif presets[0].get("id") != "starter-desktop":
        errors.append(
            f"Expected starter-desktop as presets[0] in templates/index.json, found {presets[0].get('id')!r}"
        )

    seen_ids: set[str] = set()
    for preset in presets:
        if not isinstance(preset, dict):
            errors.append("templates/index.json preset entry must be an object")
            continue
        pid = preset.get("id", "")
        if not pid or pid in seen_ids:
            errors.append(f"Duplicate or empty preset id: {pid!r}")
        seen_ids.add(pid)

        base_profile = preset.get("baseProfile")
        if base_profile not in VALID_BASE_PROFILES:
            errors.append(f"Preset {pid!r} has invalid or missing baseProfile: {base_profile!r}")

        size_tier = preset.get("sizeTier")
        if size_tier not in VALID_SIZE_TIERS:
            errors.append(f"Preset {pid!r} has invalid or missing sizeTier: {size_tier!r}")

        for field in ("name", "description"):
            loc = preset.get(field, {})
            for lang in ("en", "zh-CN"):
                if not isinstance(loc, dict) or not str(loc.get(lang, "")).strip():
                    errors.append(f"Preset {pid!r} missing {field}.{lang}")

        systems = preset.get("systems", [])
        if not isinstance(systems, list) or not systems or any(s not in VALID_SYSTEMS for s in systems):
            errors.append(f"Preset {pid!r} has invalid or empty systems list: {systems!r}")
            systems = []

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

    return errors, len(presets)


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


def _validate_driver_asset(asset: Any, label: str, errors: list[str]) -> None:
    if not isinstance(asset, dict):
        errors.append(f"{label} must be an object")
        return
    url = asset.get("url", "")
    sha = asset.get("sha256", "")
    size = asset.get("size", 0)
    if not isinstance(url, str) or not url.startswith("https://"):
        errors.append(f"{label}.url must start with https://, got {url!r}")
    if not isinstance(sha, str) or not HEX64_RE.match(sha):
        errors.append(f"{label}.sha256 must be 64 lowercase hex chars, got {sha!r}")
    if not isinstance(size, int) or size <= 0:
        errors.append(f"{label}.size must be positive int, got {size!r}")


def _validate_driver_family(
    prefix: str,
    family: dict[str, Any],
    arm64_pkgs: set[str],
    errors: list[str],
) -> int:
    latest = family.get("latest", {})
    variants = family.get("variants", {})
    if not isinstance(latest, dict) or not latest:
        errors.append(f"{prefix}.latest must be a non-empty object")
        return 0
    if not isinstance(variants, dict) or not variants:
        errors.append(f"{prefix}.variants must be a non-empty object")

    for variant, entry in latest.items():
        if not isinstance(entry, dict):
            errors.append(f"{prefix}.latest[{variant!r}] must be an object")
            continue
        for side in ("host", "guest"):
            if entry.get(side) is not None:
                _validate_driver_asset(entry[side], f"{prefix}.latest[{variant!r}].{side}", errors)
        if entry.get("guest") is None:
            continue
        for key in ("flakeAttr", "openglDriverAttr"):
            attr = entry.get(key, "")
            if attr not in arm64_pkgs:
                errors.append(
                    f"{prefix}.latest[{variant!r}].{key}={attr!r} missing from packages.aarch64-linux"
                )

    for variant, meta in (variants.items() if isinstance(variants, dict) else ()):
        if variant not in latest or latest[variant].get("guest") is None:
            continue
        for key in ("flakeAttr", "openglDriverAttr"):
            attr = meta.get(key, "")
            if attr not in arm64_pkgs:
                errors.append(
                    f"{prefix}.variants[{variant!r}].{key}={attr!r} missing from packages.aarch64-linux"
                )

    releases = family.get("releases", [])
    if not isinstance(releases, list) or not releases:
        errors.append(f"{prefix}.releases must be a non-empty list")
    else:
        for ridx, rel in enumerate(releases):
            if not isinstance(rel, dict):
                errors.append(f"{prefix}.releases[{ridx}] must be an object")
                continue
            for side in ("host", "guest"):
                for aidx, asset in enumerate(rel.get(side, [])):
                    _validate_driver_asset(asset, f"{prefix}.releases[{ridx}].{side}[{aidx}]", errors)
                    if side == "guest" and isinstance(asset, dict):
                        for key in ("flakeAttr", "openglDriverAttr"):
                            attr = asset.get(key, "")
                            if attr not in arm64_pkgs:
                                errors.append(
                                    f"{prefix}.releases[{ridx}].guest[{aidx}].{key}={attr!r} missing from packages.aarch64-linux"
                                )

    return len(latest)


def validate_panvk_hotfix_file(
    hotfix_path: Path,
    drivers: dict[str, Any],
) -> tuple[list[str], str]:
    """Validate optional drivers/panvk-hotfix.json and cross-check active sides against drivers.json."""
    if not hotfix_path.is_file():
        return [], "absent"

    errors: list[str] = []
    try:
        hotfix: Any = json.loads(hotfix_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"drivers/panvk-hotfix.json invalid JSON: {exc}"], "invalid"

    if not isinstance(hotfix, dict):
        return ["drivers/panvk-hotfix.json root must be a JSON object"], "invalid"

    schema_ver = hotfix.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        errors.append(f"drivers/panvk-hotfix.json unexpected schemaVersion: {schema_ver!r}")

    active = hotfix.get("active")
    if not isinstance(active, bool):
        errors.append(f"drivers/panvk-hotfix.json active must be a bool, got {active!r}")
        active = False

    for field in ("reason", "upstreamRepo", "baseUpstreamTag", "hotfixTag", "variant"):
        val = hotfix.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"drivers/panvk-hotfix.json.{field} must be a non-empty string")

    tracking_pr = hotfix.get("trackingPr")
    if tracking_pr is not None and (
        isinstance(tracking_pr, bool) or not isinstance(tracking_pr, int) or tracking_pr <= 0
    ):
        errors.append(f"drivers/panvk-hotfix.json.trackingPr must be a positive int, got {tracking_pr!r}")

    date = hotfix.get("date")
    if not isinstance(date, str) or not DATE_RE.match(date):
        errors.append(f"drivers/panvk-hotfix.json.date must match YYYY-MM-DD, got {date!r}")

    resolved_tag = hotfix.get("resolvedByUpstreamTag")
    if resolved_tag is not None and (not isinstance(resolved_tag, str) or not resolved_tag.strip()):
        errors.append("drivers/panvk-hotfix.json.resolvedByUpstreamTag must be a non-empty string or null")

    panvk_family = drivers.get("families", {}).get("panvk")
    if not isinstance(panvk_family, dict):
        errors.append("drivers/panvk-hotfix.json requires families.panvk in drivers.json")
        return errors, "invalid"

    if hotfix.get("upstreamRepo") != panvk_family.get("upstreamRepo"):
        errors.append(
            f"drivers/panvk-hotfix.json.upstreamRepo ({hotfix.get('upstreamRepo')!r}) "
            f"!= drivers.json families.panvk.upstreamRepo ({panvk_family.get('upstreamRepo')!r})"
        )

    variant = hotfix.get("variant", "")
    if isinstance(variant, str) and variant not in panvk_family.get("variants", {}):
        errors.append(f"drivers/panvk-hotfix.json.variant {variant!r} not in families.panvk.variants")

    sides = hotfix.get("sides")
    if not isinstance(sides, dict):
        errors.append("drivers/panvk-hotfix.json.sides must be an object")
        return errors, "active" if active else "inactive"

    unknown_sides = set(sides.keys()) - {"host", "guest"}
    if unknown_sides:
        errors.append(f"drivers/panvk-hotfix.json.sides has unknown keys: {sorted(unknown_sides)!r}")
    if "host" not in sides or "guest" not in sides:
        errors.append("drivers/panvk-hotfix.json.sides must define 'host' and 'guest'")

    for side_name in ("host", "guest"):
        side_obj = sides.get(side_name)
        if side_obj is None:
            continue
        label = f"drivers/panvk-hotfix.json.sides.{side_name}"
        if not isinstance(side_obj, dict):
            errors.append(f"{label} must be an object or null")
            continue
        name = side_obj.get("name")
        if not isinstance(name, str) or not name.strip() or "/" in name or "\\" in name:
            errors.append(f"{label}.name must be a non-empty filename")
        url = side_obj.get("url", "")
        sha = side_obj.get("sha256", "")
        size = side_obj.get("size", 0)
        if not isinstance(url, str) or not url.startswith("https://") or len(url) <= len("https://") or any(ch.isspace() for ch in url):
            errors.append(f"{label}.url must be a valid https:// URL, got {url!r}")
        if not isinstance(sha, str) or not HEX64_RE.match(sha):
            errors.append(f"{label}.sha256 must be 64 lowercase hex chars, got {sha!r}")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            errors.append(f"{label}.size must be positive int, got {size!r}")
        tag = side_obj.get("tag")
        if tag is not None and (not isinstance(tag, str) or not tag.strip()):
            errors.append(f"{label}.tag must be a non-empty string when set")
        s_date = side_obj.get("date")
        if s_date is not None and (not isinstance(s_date, str) or not DATE_RE.match(s_date)):
            errors.append(f"{label}.date must match YYYY-MM-DD when set")

    if active:
        if sides.get("host") is None and sides.get("guest") is None:
            errors.append("drivers/panvk-hotfix.json is active but both sides.host and sides.guest are null")
        else:
            latest_entry = panvk_family.get("latest", {}).get(variant)
            releases = panvk_family.get("releases", [])
            hotfix_tag = hotfix.get("hotfixTag")
            if not isinstance(latest_entry, dict):
                errors.append(f"drivers.json families.panvk.latest[{variant!r}] missing for active panvk-hotfix")
            else:
                for side_name in ("host", "guest"):
                    side_obj = sides.get(side_name)
                    if not isinstance(side_obj, dict):
                        continue
                    live_side = latest_entry.get(side_name)
                    expected_tag = side_obj.get("tag") or hotfix_tag
                    if not isinstance(live_side, dict):
                        errors.append(
                            f"drivers.json families.panvk.latest[{variant!r}].{side_name} missing for active panvk-hotfix"
                        )
                    else:
                        for key, expected in (
                            ("name", side_obj.get("name")),
                            ("url", side_obj.get("url")),
                            ("sha256", side_obj.get("sha256")),
                            ("size", side_obj.get("size")),
                            ("tag", expected_tag),
                        ):
                            if live_side.get(key) != expected:
                                errors.append(
                                    f"drivers.json families.panvk.latest[{variant!r}].{side_name}.{key} "
                                    f"({live_side.get(key)!r}) != panvk-hotfix ({expected!r})"
                                )

            if not isinstance(releases, list) or not releases or releases[0].get("tag") != hotfix_tag:
                errors.append(
                    f"drivers.json families.panvk.releases[0].tag must equal active panvk-hotfix hotfixTag {hotfix_tag!r}"
                )
            else:
                top_rel = releases[0]
                for side_name in ("host", "guest"):
                    side_obj = sides.get(side_name)
                    if not isinstance(side_obj, dict):
                        continue
                    rel_items = [
                        a for a in (top_rel.get(side_name) or [])
                        if isinstance(a, dict) and a.get("variant") == variant
                    ]
                    if not rel_items:
                        errors.append(
                            f"drivers.json families.panvk.releases[0].{side_name} missing variant {variant!r} for active panvk-hotfix"
                        )
                    else:
                        item = rel_items[0]
                        if item.get("url") != side_obj.get("url") or item.get("sha256") != side_obj.get("sha256"):
                            errors.append(
                                f"drivers.json families.panvk.releases[0].{side_name}[{variant!r}] does not match active panvk-hotfix"
                            )

    return errors, "active" if active else "inactive"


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

    # 1. Verify schemaVersion == 1, top-level Turnip catalog, extra families (panvk), and deviceRules.
    if drivers.get("schemaVersion") != 1:
        errors.append(f"drivers.json unexpected schemaVersion: {drivers.get('schemaVersion')!r}")

    _validate_driver_family("drivers.json", drivers, arm64_pkgs, errors)

    families = drivers.get("families", {})
    family_summary: list[str] = []
    if not isinstance(families, dict) or "panvk" not in families:
        errors.append("drivers.json missing required families.panvk entry")
    else:
        for fam_id, fam in families.items():
            if not isinstance(fam, dict):
                errors.append(f"drivers.json families[{fam_id!r}] must be an object")
                continue
            for req_key in ("upstreamRepo", "libPrefix", "icdFileName", "kernelDevice"):
                if not isinstance(fam.get(req_key), str) or not fam[req_key].strip():
                    errors.append(f"drivers.json families[{fam_id!r}] missing non-empty {req_key}")
            dname = fam.get("displayName")
            for lang in ("en", "zh-CN"):
                if not isinstance(dname, dict) or not str(dname.get(lang, "")).strip():
                    errors.append(f"drivers.json families[{fam_id!r}] missing displayName.{lang}")
            cnt = _validate_driver_family(f"drivers.json families[{fam_id!r}]", fam, arm64_pkgs, errors)
            family_summary.append(f"{fam_id}:{cnt}")

    dr = drivers.get("deviceRules", {})
    if isinstance(dr, dict):
        for ridx, rule in enumerate(dr.get("unsupportedRules", [])):
            if not isinstance(rule, dict):
                errors.append(f"drivers.json deviceRules.unsupportedRules[{ridx}] must be an object")
                continue
            if not str(rule.get("id", "")).strip():
                errors.append(f"drivers.json deviceRules.unsupportedRules[{ridx}] missing id")
            rx = rule.get("rendererRegex", "")
            if rx:
                try:
                    re.compile(rx)
                except re.error as exc:
                    errors.append(f"drivers.json unsupportedRules[{ridx}].rendererRegex invalid: {exc}")
            reason = rule.get("reason")
            for lang in ("en", "zh-CN"):
                if not isinstance(reason, dict) or not str(reason.get(lang, "")).strip():
                    errors.append(f"drivers.json unsupportedRules[{ridx}] missing reason.{lang}")
        for ridx, rule in enumerate(dr.get("familyRules", [])):
            if not isinstance(rule, dict):
                errors.append(f"drivers.json deviceRules.familyRules[{ridx}] must be an object")
                continue
            fam_id = rule.get("family", "")
            var_name = rule.get("variant", "")
            rx = rule.get("rendererRegex", "")
            if rx:
                try:
                    re.compile(rx)
                except re.error as exc:
                    errors.append(f"drivers.json familyRules[{ridx}].rendererRegex invalid: {exc}")
            if not isinstance(families, dict) or fam_id not in families:
                errors.append(f"drivers.json familyRules[{ridx}] references unknown family {fam_id!r}")
            elif var_name not in families[fam_id].get("variants", {}):
                errors.append(
                    f"drivers.json familyRules[{ridx}] references unknown variant {var_name!r} in family {fam_id!r}"
                )

    # 2. Verify every preset in templates/index.json has valid baseProfile, bilingual fields, sizeTier, thin customApps, and exported flake attrs.
    tpl_errors, preset_count = validate_templates(templates, arm64_pkgs, x64_pkgs)
    errors.extend(tpl_errors)

    # 3. Verify store/index.json matches exported flake packages and trimPackagesJson schema.
    idx_errors, idx_count = validate_store_index(REPO_ROOT / "store" / "index.json", arm64_pkgs, x64_pkgs)
    errors.extend(idx_errors)

    # 4. Verify store/featured.json schema and oronix-packages flake cross-references.
    feat_errors, feat_count = validate_featured(REPO_ROOT / "store" / "featured.json", arm64_pkgs, x64_pkgs)
    errors.extend(feat_errors)

    # 5. Verify drivers/panvk-hotfix.json (if present) and active consistency with drivers.json.
    hotfix_errors, hotfix_state = validate_panvk_hotfix_file(
        REPO_ROOT / "drivers" / "panvk-hotfix.json", drivers
    )
    errors.extend(hotfix_errors)

    # 6. Verify compat/app-recipes.json schema, tokens, and appEnvDefaults security denylist.
    compat_errors, compat_count = validate_app_recipes(REPO_ROOT / "compat" / "app-recipes.json")
    errors.extend(compat_errors)

    # 7. Verify legacyPackages.<system>.bases.{desktop,cli} exports and derivation names.
    try:
        bases_by_sys = eval_flake_bases(REPO_ROOT)
    except RuntimeError as exc:
        errors.append(str(exc))
        bases_verified = 0
    else:
        bases_errors, bases_verified = validate_bases_metadata(bases_by_sys)
        errors.extend(bases_errors)

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"Cross-validation OK: {len(drivers.get('latest', {}))} Turnip variants, "
        f"families=[{', '.join(family_summary)}], "
        f"panvk-hotfix={hotfix_state}, "
        f"{preset_count} official presets, "
        f"{len(arm64_pkgs)} aarch64-linux packages, {len(x64_pkgs)} x86_64-linux packages, "
        f"{idx_count} store/index.json entries, {feat_count} store/featured.json items, "
        f"{compat_count} compat recipe entries, {bases_verified} base profiles verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
