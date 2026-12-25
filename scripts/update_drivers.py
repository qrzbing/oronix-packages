#!/usr/bin/env python3
"""Update drivers/drivers.json from upstream Turnip and PanVK releases.

Pure Python 3 standard library implementation (zero third-party dependencies).
"""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
CATALOG_REVISION = 2
DEFAULT_UPSTREAM_REPO = "The412Banner/Banners-Turnip"
DEFAULT_PANVK_REPO = "zenithblue-oss/panvk-kbase-android"
DEFAULT_MAX_RELEASES = 10
DEFAULT_MAX_PANVK_RELEASES = 5
DEFAULT_OUTPUT = "drivers/drivers.json"
DEFAULT_PANVK_HOTFIX = "drivers/panvk-hotfix.json"
USER_AGENT = "oronix-packages-driver-updater/1.0"

PANVK_FAMILY_ID = "panvk"
PANVK_VARIANT = "PanVK-Universal"
PANVK_SLUG = "universal"

KNOWN_VARIANT_ORDER: tuple[str, ...] = (
    "Standard",
    "A8xx",
    "Banners-AIO",
    "8G2-OneUI",
    "710-720-Test",
)

KNOWN_VARIANT_CANONICAL: dict[str, str] = {
    v.lower(): v for v in KNOWN_VARIANT_ORDER
}

KNOWN_VARIANT_META: dict[str, dict[str, Any]] = {
    "Standard": {
        "description": {
            "en": "Adreno 6xx / 7xx (Snapdragon 8 Gen 3 & earlier)",
            "zh-CN": "Adreno 6xx / 7xx（骁龙 8 Gen 3 及更早）",
        },
        "fallbackOrder": ["Standard", "Banners-AIO"],
    },
    "A8xx": {
        "description": {
            "en": "Adreno 8xx (Snapdragon 8 Elite, experimental)",
            "zh-CN": "Adreno 8xx（骁龙 8 Elite 等，实验性）",
        },
        "fallbackOrder": ["A8xx", "Banners-AIO"],
    },
    "Banners-AIO": {
        "description": {
            "en": "All-in-One Adreno bundle",
            "zh-CN": "全系 Adreno 合并版",
        },
        "fallbackOrder": ["Banners-AIO", "Standard"],
    },
    "8G2-OneUI": {
        "description": {
            "en": "Snapdragon 8 Gen 2 One UI flicker fix",
            "zh-CN": "骁龙 8 Gen 2 One UI 闪烁修复",
        },
        "fallbackOrder": ["8G2-OneUI", "Standard", "Banners-AIO"],
    },
    "710-720-Test": {
        "description": {
            "en": "Adreno 710 / 720 / 722 (experimental)",
            "zh-CN": "Adreno 710 / 720 / 722（实验性）",
        },
        "fallbackOrder": ["710-720-Test", "Standard"],
    },
}

PANVK_VARIANTS_META: dict[str, dict[str, Any]] = {
    PANVK_VARIANT: {
        "slug": PANVK_SLUG,
        "flakeAttr": f"panvk-{PANVK_SLUG}",
        "openglDriverAttr": f"opengl-driver-panvk-{PANVK_SLUG}",
        "description": {
            "en": "Mali / Immortalis v6–v14 (Dimensity, XRING O1, Tensor G1–G4, Exynos Mali)",
            "zh-CN": "Mali / Immortalis v6–v14（天玑、玄戒 O1、Tensor G1–G4、Exynos Mali）",
        },
        "fallbackOrder": [PANVK_VARIANT],
    },
}

# Migrated from Oronix TurnipLogic.java; top-level Adreno fields stay frozen for v0.5.0-v0.5.3 compat.
DEVICE_RULES: dict[str, Any] = {
    "adrenoRegex": r"adreno[^0-9]*([6-9][0-9]{2})",
    "nonAdrenoKeywords": [
        "mali",
        "immortalis",
        "xclipse",
        "powervr",
        "maleoon",
        "vivante",
        "swiftshader",
    ],
    "adrenoRules": [
        {
            "adrenoNumbers": [740],
            "requireSamsung": True,
            "requireOneUi": True,
            "variant": "8G2-OneUI",
        },
        {
            "minAdreno": 800,
            "maxAdreno": 999,
            "variant": "A8xx",
        },
        {
            "adrenoNumbers": [710, 720, 722],
            "variant": "710-720-Test",
        },
        {
            "minAdreno": 600,
            "maxAdreno": 799,
            "variant": "Standard",
        },
    ],
    "socRules": [
        {
            "prefixes": ["SM8550", "QCS8550", "QCM8550"],
            "requireSamsung": True,
            "requireOneUi": True,
            "variant": "8G2-OneUI",
        },
        {
            "prefixes": ["SM8750", "SM8735", "SM8850", "SM8845", "QCS8750"],
            "variant": "A8xx",
        },
        {
            "prefixes": ["SM6450", "SM7435", "SM7550", "SM7635", "SM7750"],
            "variant": "710-720-Test",
        },
        {
            "prefixes": [
                "SM8650",
                "SM8635",
                "SM8550",
                "SM8475",
                "SM8450",
                "SM8350",
                "SM8250",
                "SM8150",
                "SM7675",
                "SM7475",
                "SM7450",
                "SM7325",
                "SM7250",
                "SM7150",
                "SM7125",
                "QCS8550",
                "QCM8550",
            ],
            "variant": "Standard",
        },
    ],
    "unsupportedRules": [
        {
            "id": "mali-v15",
            "rendererRegex": r"(?:mali|immortalis)[^a-z0-9]*g2(?:[^0-9]|$)",
            "socPrefixes": ["XRING O3", "XRINGO3"],
            "reason": {
                "en": "Mali-G2 (Arch v15) is not yet supported by PanVK (v6–v14 only); avoid installing PanVK to prevent black screens or crashes.",
                "zh-CN": "Mali-G2（Arch v15，如玄戒 O3）暂未被 PanVK 支持（当前仅支持 v6–v14），请勿安装 PanVK 以免黑屏或闪退。",
            },
        },
        {
            "id": "mali-legacy",
            "rendererRegex": r"mali[^a-z0-9]*(?:t[678][0-9]{2}|[234][057]0)(?:[^0-9]|$)",
            "socPrefixes": [],
            "reason": {
                "en": "Legacy Mali Utgard/Midgard GPUs (pre-Bifrost) have no PanVK Vulkan driver.",
                "zh-CN": "早期 Mali Utgard / Midgard GPU（Bifrost 之前架构）不支持 PanVK 驱动。",
            },
        },
        {
            "id": "powervr",
            "rendererRegex": r"(?:powervr|img\s*(?:dxt|bxm|bxs|cxt|ge|gm|rogue))",
            "socPrefixes": ["TENSOR G5", "MT6855"],
            "reason": {
                "en": "PowerVR GPUs (e.g. Pixel 10 Tensor G5) have no open-source Linux direct-passthrough Vulkan driver yet; use wl_shm software rendering.",
                "zh-CN": "PowerVR GPU（如 Pixel 10 Tensor G5）目前尚无开源 Linux 直通 Vulkan 驱动，当前将使用 wl_shm 软件呈现。",
            },
        },
        {
            "id": "xclipse",
            "rendererRegex": r"xclipse",
            "socPrefixes": ["S5E9925", "S5E9945", "S5E9955", "S5E8845", "S5E8855"],
            "reason": {
                "en": "Samsung Xclipse (RDNA) is not yet supported for direct passthrough (tracked for future Mesa RADV support); use wl_shm for now.",
                "zh-CN": "三星 Xclipse（RDNA）暂不支持直通加速（后续评估 Mesa RADV 路线），当前请使用 wl_shm。",
            },
        },
        {
            "id": "maleoon",
            "rendererRegex": r"maleoon",
            "socPrefixes": ["KIRIN9000S", "KIRIN9010", "KIRIN9020"],
            "reason": {
                "en": "Huawei Maleoon GPUs have no open-source Vulkan passthrough driver; use wl_shm software rendering.",
                "zh-CN": "华为 Maleoon GPU 尚无开源 Vulkan 直通驱动，当前将使用 wl_shm 软件呈现。",
            },
        },
        {
            "id": "adreno-legacy",
            "rendererRegex": r"adreno[^0-9]*([1-5][0-9]{2})",
            "socPrefixes": [],
            "reason": {
                "en": "Adreno 5xx and earlier GPUs are not supported by Turnip (Adreno 6xx+ required).",
                "zh-CN": "Adreno 5xx 及更早 GPU 不受 Turnip 支持（需 Adreno 6xx 及以上）。",
            },
        },
        {
            "id": "software",
            "rendererRegex": r"(?:swiftshader|llvmpipe|softpipe|vivante)",
            "socPrefixes": [],
            "reason": {
                "en": "Software or unsupported GPU detected; hardware Vulkan passthrough is unavailable.",
                "zh-CN": "检测到软件渲染器或不支持的 GPU，无法启用硬件 Vulkan 直通。",
            },
        },
    ],
    "familyRules": [
        {
            "family": PANVK_FAMILY_ID,
            "variant": PANVK_VARIANT,
            "rendererRegex": r"(?:mali|immortalis)[^a-z0-9]*(?:g1[\s-]*(?:ultra|premium|pro)|g[35679][0-9]{1,2})(?:[^0-9]|$)",
            "socPrefixes": [
                "MT6993",
                "MT6991",
                "MT6989",
                "MT6985",
                "MT6983",
                "MT6899",
                "MT6897",
                "MT6895",
                "MT6893",
                "MT6886",
                "MT6878",
                "MT6877",
                "XRING O1",
                "XRINGO1",
                "GS101",
                "GS201",
                "TENSOR G1",
                "TENSOR G2",
                "TENSOR G3",
                "TENSOR G4",
                "S5E9840",
                "S5E9830",
                "S5E8835",
                "S5E8825",
            ],
        },
    ],
}

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG_SEP_RE = re.compile(r"[^a-z0-9]+")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_EXACT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PANVK_PRERELEASE_TAG_RE = re.compile(
    r"(?:^|[-_.])(?:rc\d*|beta\d*|alpha\d*|dev|lowmem)(?:$|[-_.])",
    re.IGNORECASE,
)
_PANVK_EXCLUDED_TOKENS: tuple[str, ...] = (
    "gamehub",
    "winlator",
    "bannerlator",
    "cmod",
    "ludashi",
    ".adpkg.",
)


def variant_slug(variant: str) -> str:
    """Return a deterministic Nix-friendly lowercase slug for a Turnip variant."""
    slug = _SLUG_SEP_RE.sub("-", variant.strip().lower()).strip("-")
    if not slug:
        raise ValueError(f"Cannot derive slug from empty variant: {variant!r}")
    return slug


def normalize_variant_name(raw: str) -> str:
    """Normalize known variant names to canonical casing while preserving future ones."""
    cleaned = raw.strip()
    if not cleaned:
        return "Standard"
    return KNOWN_VARIANT_CANONICAL.get(cleaned.lower(), cleaned)


def variant_rank(variant: str) -> tuple[int, str]:
    """Sort key placing canonical variants in Oronix order, then future variants alphabetically."""
    try:
        idx = KNOWN_VARIANT_ORDER.index(variant)
    except ValueError:
        idx = len(KNOWN_VARIANT_ORDER)
    return (idx, variant.lower())


def classify_turnip_asset(asset_name: str, tag_name: str) -> tuple[str, str] | None:
    """Classify a release asset matching Oronix MirrorLogic.classifyTurnipVariant.

    Returns (side, variant) where side is 'host' or 'guest', or None if unrelated.
    """
    if not asset_name:
        return None
    lower = asset_name.lower()
    if not lower.startswith("turnip") or not lower.endswith(".zip"):
        return None
    if lower.endswith("-wayland.zip"):
        return None

    is_linux = lower.endswith("-linux.zip")
    side = "guest" if is_linux else "host"
    stem = asset_name[: -(10 if is_linux else 4)]
    stem_lower = stem.lower()

    prefix = f"turnip-{tag_name.lower()}" if tag_name else ""
    if (
        prefix
        and stem_lower.startswith(prefix)
        and (
            len(stem) == len(prefix)
            or stem[len(prefix)] in ("-", "_")
        )
    ):
        rest = stem[len(prefix) :]
    elif stem_lower.startswith("turnip-") or stem_lower.startswith("turnip_"):
        rest = stem[7:]
    else:
        rest = stem

    rest = rest.lstrip("-_")
    variant = "Standard" if not rest else normalize_variant_name(rest)
    return (side, variant)


def classify_panvk_asset(asset_name: str, tag_name: str = "") -> tuple[str, str] | None:
    """Classify a zenithblue-oss/panvk-kbase-android release asset.

    Only accepts generic *-adrenotools.zip (host) and *-EMULATOR.zip (guest),
    explicitly excluding gamehub/winlator/bannerlator/cmod/ludashi/adpkg wrappers.
    """
    _ = tag_name
    if not asset_name:
        return None
    lower = asset_name.lower()
    if not lower.endswith(".zip"):
        return None
    if not (lower.startswith("mesa-panvk") or lower.startswith("panvk")):
        return None
    if any(tok in lower for tok in _PANVK_EXCLUDED_TOKENS):
        return None
    if lower.endswith("-adrenotools.zip"):
        return ("host", PANVK_VARIANT)
    if lower.endswith("-emulator.zip"):
        return ("guest", PANVK_VARIANT)
    return None


def is_panvk_prerelease(rel: dict[str, Any]) -> bool:
    """Return True if a PanVK release is a prerelease or lowmem/dev build."""
    if rel.get("prerelease"):
        return True
    tag = str(rel.get("tag_name") or "").strip()
    return bool(_PANVK_PRERELEASE_TAG_RE.search(tag))


def normalize_sha256(raw: str | None) -> str:
    """Extract and validate a lowercase 64-hex SHA-256 digest (accepts 'sha256:...' prefix)."""
    if not raw or not isinstance(raw, str):
        return ""
    s = raw.strip().lower()
    if s.startswith("sha256:"):
        s = s[7:]
    return s if _HEX64_RE.match(s) else ""


def extract_date(raw_ts: str | None) -> str:
    """Extract YYYY-MM-DD from an ISO-8601 timestamp string."""
    if not raw_ts or not isinstance(raw_ts, str):
        return ""
    m = _ISO_DATE_RE.match(raw_ts.strip())
    return m.group(1) if m else ""


def normalize_iso_timestamp(raw_ts: str | None) -> str:
    """Normalize an ISO-8601 timestamp to UTC 'YYYY-MM-DDTHH:MM:SSZ', or '' if invalid."""
    if not raw_ts or not isinstance(raw_ts, str):
        return ""
    s = raw_ts.strip()
    if not s:
        return ""
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(s)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    else:
        dt = dt.astimezone(_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _github_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_github_releases(
    repo: str, max_releases: int, token: str | None = None
) -> list[dict[str, Any]]:
    """Fetch recent GitHub releases via the REST API."""
    # Fetch slightly more than max_releases in case drafts or non-driver tags exist.
    per_page = min(100, max(max_releases * 2, 20))
    url = f"https://api.github.com/repos/{repo}/releases?per_page={per_page}"
    req = urllib.request.Request(url, headers=_github_headers(token))
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON list from GitHub releases API, got {type(data).__name__}")
    return data


def compute_url_sha256(url: str, token: str | None = None) -> tuple[str, int]:
    """Stream-download an asset URL and return (hex_sha256, byte_size)."""
    headers = {"User-Agent": USER_AGENT}
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    h = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=120) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def build_variant_metadata(variant: str) -> dict[str, Any]:
    """Build the catalog metadata entry for a single Turnip variant."""
    slug = variant_slug(variant)
    known = KNOWN_VARIANT_META.get(variant)
    if known is not None:
        desc = dict(known["description"])
        fallback = list(known["fallbackOrder"])
    else:
        desc = {
            "en": "Other variant",
            "zh-CN": "其他变体",
        }
        fallback = []
        for cand in (variant, "Standard", "Banners-AIO"):
            if cand not in fallback:
                fallback.append(cand)
    return {
        "slug": slug,
        "flakeAttr": f"turnip-{slug}",
        "openglDriverAttr": f"opengl-driver-turnip-{slug}",
        "description": desc,
        "fallbackOrder": fallback,
    }


def build_panvk_family(
    raw_releases: list[dict[str, Any]],
    *,
    upstream_repo: str = DEFAULT_PANVK_REPO,
    max_releases: int = DEFAULT_MAX_PANVK_RELEASES,
    download_fallback: bool = True,
    token: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Build the families.panvk catalog object from GitHub release objects.

    Filters out drafts, prereleases, and -lowmem/-dev tags so stable releases
    exclusively populate latest and releases.
    """
    if max_releases < 1:
        raise ValueError("--max-panvk-releases must be >= 1")

    releases_out: list[dict[str, Any]] = []
    newest_published_iso = ""

    for rel in raw_releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or is_panvk_prerelease(rel):
            continue

        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue

        raw_ts = rel.get("published_at") or rel.get("created_at") or ""
        rel_date = extract_date(raw_ts)
        rel_iso = normalize_iso_timestamp(raw_ts)

        host_by_variant: dict[str, dict[str, Any]] = {}
        guest_by_variant: dict[str, dict[str, Any]] = {}

        assets = rel.get("assets") or []
        if not isinstance(assets, list):
            continue

        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip()
            url = str(asset.get("browser_download_url") or "").strip()
            if not name or not url:
                continue

            classified = classify_panvk_asset(name, tag)
            if classified is None:
                continue
            side, variant = classified

            sha256 = normalize_sha256(asset.get("digest"))
            size = int(asset.get("size") or 0)
            if not sha256 and download_fallback:
                sha256, dl_size = compute_url_sha256(url, token=token)
                if size <= 0:
                    size = dl_size

            meta = PANVK_VARIANTS_META[variant]
            entry: dict[str, Any] = {
                "variant": variant,
                "slug": meta["slug"],
                "name": name,
                "url": url,
                "sha256": sha256,
                "size": size,
            }
            if side == "guest":
                entry["flakeAttr"] = meta["flakeAttr"]
                entry["openglDriverAttr"] = meta["openglDriverAttr"]
                guest_by_variant.setdefault(variant, entry)
            else:
                host_by_variant.setdefault(variant, entry)

        if not host_by_variant and not guest_by_variant:
            continue

        if rel_iso and not newest_published_iso:
            newest_published_iso = rel_iso

        releases_out.append(
            {
                "tag": tag,
                "date": rel_date,
                "prerelease": False,
                "host": list(host_by_variant.values()),
                "guest": list(guest_by_variant.values()),
            }
        )
        if len(releases_out) >= max_releases:
            break

    latest_map: dict[str, dict[str, Any]] = {}
    for variant, meta in PANVK_VARIANTS_META.items():
        latest_host: dict[str, Any] | None = None
        latest_guest: dict[str, Any] | None = None
        for rel in releases_out:
            if latest_host is None:
                for a in rel["host"]:
                    if a["variant"] == variant:
                        latest_host = {
                            "name": a["name"],
                            "url": a["url"],
                            "sha256": a["sha256"],
                            "size": a["size"],
                            "tag": rel["tag"],
                            "date": rel["date"],
                        }
                        break
            if latest_guest is None:
                for a in rel["guest"]:
                    if a["variant"] == variant:
                        latest_guest = {
                            "name": a["name"],
                            "url": a["url"],
                            "sha256": a["sha256"],
                            "size": a["size"],
                            "tag": rel["tag"],
                            "date": rel["date"],
                        }
                        break
            if latest_host is not None and latest_guest is not None:
                break

        if latest_host is None and latest_guest is None:
            continue

        primary = latest_guest if latest_guest is not None else latest_host
        assert primary is not None
        latest_map[variant] = {
            "tag": primary["tag"],
            "date": primary["date"],
            "slug": meta["slug"],
            "flakeAttr": meta["flakeAttr"],
            "openglDriverAttr": meta["openglDriverAttr"],
            "host": latest_host,
            "guest": latest_guest,
        }

    family_obj: dict[str, Any] = {
        "displayName": {
            "en": "PanVK (Mali)",
            "zh-CN": "PanVK（Mali）",
        },
        "upstreamRepo": upstream_repo,
        "libPrefix": "libvulkan_panfrost",
        "icdFileName": "panfrost_icd.aarch64.json",
        "kernelDevice": "/dev/mali0",
        "variants": PANVK_VARIANTS_META,
        "latest": latest_map,
        "releases": releases_out,
    }
    return family_obj, newest_published_iso


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_hotfix_side(side_name: str, side_obj: Any) -> None:
    if not isinstance(side_obj, dict):
        raise ValueError(f"panvk-hotfix sides.{side_name} must be a JSON object or null")

    name = side_obj.get("name")
    if not isinstance(name, str) or not name.strip() or "/" in name or "\\" in name:
        raise ValueError(f"panvk-hotfix sides.{side_name}.name must be a non-empty filename")

    url = side_obj.get("url")
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or len(url) <= len("https://")
        or any(ch.isspace() for ch in url)
    ):
        raise ValueError(f"panvk-hotfix sides.{side_name}.url must be a valid https:// URL")

    sha256 = side_obj.get("sha256")
    if not isinstance(sha256, str) or not _HEX64_RE.match(sha256):
        raise ValueError(f"panvk-hotfix sides.{side_name}.sha256 must be 64 lowercase hex chars")

    size = side_obj.get("size")
    if not _is_positive_int(size):
        raise ValueError(f"panvk-hotfix sides.{side_name}.size must be a positive integer")

    tag = side_obj.get("tag")
    if tag is not None and (not isinstance(tag, str) or not tag.strip()):
        raise ValueError(f"panvk-hotfix sides.{side_name}.tag must be a non-empty string when set")

    date = side_obj.get("date")
    if date is not None and (not isinstance(date, str) or not _EXACT_DATE_RE.match(date)):
        raise ValueError(f"panvk-hotfix sides.{side_name}.date must match YYYY-MM-DD when set")


def validate_panvk_hotfix(
    hotfix: Any,
    *,
    expected_upstream_repo: str | None = None,
) -> dict[str, Any]:
    """Validate a declarative PanVK hotfix overlay object and return it."""
    if not isinstance(hotfix, dict):
        raise ValueError("panvk-hotfix root must be a JSON object")

    schema_ver = hotfix.get("schemaVersion")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        raise ValueError(f"panvk-hotfix schemaVersion must be 1, got {schema_ver!r}")

    active = hotfix.get("active")
    if not isinstance(active, bool):
        raise ValueError(f"panvk-hotfix active must be a boolean, got {active!r}")

    for field in ("reason", "upstreamRepo", "baseUpstreamTag", "hotfixTag", "variant"):
        val = hotfix.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"panvk-hotfix.{field} must be a non-empty string")

    if expected_upstream_repo is not None and hotfix["upstreamRepo"] != expected_upstream_repo:
        raise ValueError(
            f"panvk-hotfix.upstreamRepo ({hotfix['upstreamRepo']!r}) must match "
            f"families.panvk.upstreamRepo ({expected_upstream_repo!r})"
        )

    tracking_pr = hotfix.get("trackingPr")
    if tracking_pr is not None and not _is_positive_int(tracking_pr):
        raise ValueError(f"panvk-hotfix.trackingPr must be a positive integer, got {tracking_pr!r}")

    date = hotfix.get("date")
    if not isinstance(date, str) or not _EXACT_DATE_RE.match(date):
        raise ValueError(f"panvk-hotfix.date must match YYYY-MM-DD, got {date!r}")

    variant = hotfix["variant"]
    if variant not in PANVK_VARIANTS_META:
        raise ValueError(f"panvk-hotfix.variant {variant!r} is not a known PanVK variant")

    resolved_tag = hotfix.get("resolvedByUpstreamTag")
    if resolved_tag is not None and (not isinstance(resolved_tag, str) or not resolved_tag.strip()):
        raise ValueError("panvk-hotfix.resolvedByUpstreamTag must be a non-empty string or null")

    sides = hotfix.get("sides")
    if not isinstance(sides, dict):
        raise ValueError("panvk-hotfix.sides must be a JSON object")

    unknown_sides = set(sides.keys()) - {"host", "guest"}
    if unknown_sides:
        raise ValueError(f"panvk-hotfix.sides has unknown keys: {sorted(unknown_sides)!r}")
    if "host" not in sides or "guest" not in sides:
        raise ValueError("panvk-hotfix.sides must define 'host' and 'guest' keys")

    for side_name in ("host", "guest"):
        if sides[side_name] is not None:
            _validate_hotfix_side(side_name, sides[side_name])

    if active and sides["host"] is None and sides["guest"] is None:
        raise ValueError("Active panvk-hotfix must specify at least one of sides.host or sides.guest")

    return hotfix


def load_panvk_hotfix(path: Path | str) -> dict[str, Any]:
    """Load and strictly validate a declarative PanVK hotfix JSON file."""
    hotfix_path = Path(path)
    data = json.loads(hotfix_path.read_text(encoding="utf-8"))
    return validate_panvk_hotfix(data)


def apply_panvk_hotfix(
    panvk_family: dict[str, Any],
    hotfix: dict[str, Any] | None,
) -> dict[str, Any]:
    """Apply an active PanVK hotfix overlay onto families.panvk.

    When hotfix is None or inactive (active is False), returns panvk_family untouched.
    Strictly preserves families.panvk.upstreamRepo so Oronix clients keep automatic
    switchback visibility to upstream releases.
    """
    if hotfix is None:
        return panvk_family
    if not isinstance(hotfix, dict):
        raise ValueError("panvk-hotfix must be a JSON object or None")
    active = hotfix.get("active")
    if not isinstance(active, bool):
        raise ValueError(f"panvk-hotfix active must be a boolean, got {active!r}")
    if not active:
        return panvk_family

    expected_repo = str(panvk_family.get("upstreamRepo") or "").strip() or None
    validate_panvk_hotfix(hotfix, expected_upstream_repo=expected_repo)

    result = copy.deepcopy(panvk_family)
    variant = hotfix["variant"]
    meta = PANVK_VARIANTS_META[variant]
    hotfix_tag = hotfix["hotfixTag"]
    hotfix_date = hotfix["date"]
    sides = hotfix["sides"]
    host_side = sides.get("host")
    guest_side = sides.get("guest")

    latest_map = result.setdefault("latest", {})
    existing_latest = latest_map.get(variant) if isinstance(latest_map.get(variant), dict) else {}

    new_host = copy.deepcopy(existing_latest.get("host"))
    new_guest = copy.deepcopy(existing_latest.get("guest"))

    if host_side is not None:
        new_host = {
            "name": host_side["name"],
            "url": host_side["url"],
            "sha256": host_side["sha256"],
            "size": host_side["size"],
            "tag": host_side.get("tag") or hotfix_tag,
            "date": host_side.get("date") or hotfix_date,
        }

    if guest_side is not None:
        new_guest = {
            "name": guest_side["name"],
            "url": guest_side["url"],
            "sha256": guest_side["sha256"],
            "size": guest_side["size"],
            "tag": guest_side.get("tag") or hotfix_tag,
            "date": guest_side.get("date") or hotfix_date,
        }

    primary = new_guest if new_guest is not None else new_host
    assert primary is not None
    latest_map[variant] = {
        "tag": primary["tag"],
        "date": primary["date"],
        "slug": meta["slug"],
        "flakeAttr": meta["flakeAttr"],
        "openglDriverAttr": meta["openglDriverAttr"],
        "host": new_host,
        "guest": new_guest,
    }

    # Prepend or merge the hotfix release entry at index 0 without duplicate tags.
    existing_releases = list(result.get("releases") or [])
    merged_host: list[dict[str, Any]] = []
    merged_guest: list[dict[str, Any]] = []
    remaining_releases: list[dict[str, Any]] = []

    for rel in existing_releases:
        if isinstance(rel, dict) and rel.get("tag") == hotfix_tag:
            merged_host.extend(
                a for a in (rel.get("host") or [])
                if not (host_side is not None and isinstance(a, dict) and a.get("variant") == variant)
            )
            merged_guest.extend(
                a for a in (rel.get("guest") or [])
                if not (guest_side is not None and isinstance(a, dict) and a.get("variant") == variant)
            )
        else:
            remaining_releases.append(rel)

    if host_side is not None:
        merged_host.append(
            {
                "variant": variant,
                "slug": meta["slug"],
                "name": host_side["name"],
                "url": host_side["url"],
                "sha256": host_side["sha256"],
                "size": host_side["size"],
            }
        )

    if guest_side is not None:
        merged_guest.append(
            {
                "variant": variant,
                "slug": meta["slug"],
                "name": guest_side["name"],
                "url": guest_side["url"],
                "sha256": guest_side["sha256"],
                "size": guest_side["size"],
                "flakeAttr": meta["flakeAttr"],
                "openglDriverAttr": meta["openglDriverAttr"],
            }
        )

    hotfix_release: dict[str, Any] = {
        "tag": hotfix_tag,
        "date": hotfix_date,
        "prerelease": False,
        "host": merged_host,
        "guest": merged_guest,
    }
    result["releases"] = [hotfix_release] + remaining_releases
    # Guarantee upstreamRepo is strictly preserved.
    result["upstreamRepo"] = panvk_family["upstreamRepo"]
    return result


def build_catalog(
    raw_releases: list[dict[str, Any]],
    *,
    upstream_repo: str = DEFAULT_UPSTREAM_REPO,
    max_releases: int = DEFAULT_MAX_RELEASES,
    panvk_releases: list[dict[str, Any]] | None = None,
    panvk_repo: str = DEFAULT_PANVK_REPO,
    max_panvk_releases: int = DEFAULT_MAX_PANVK_RELEASES,
    panvk_hotfix: dict[str, Any] | None = None,
    download_fallback: bool = True,
    token: str | None = None,
    existing_catalog: dict[str, Any] | None = None,
    fallback_generated_at: str | None = None,
) -> dict[str, Any]:
    """Transform GitHub release objects into the deterministic Oronix driver catalog."""
    if max_releases < 1:
        raise ValueError("--max-releases must be >= 1")

    releases_out: list[dict[str, Any]] = []
    discovered_variants: set[str] = set()
    newest_published_iso = ""

    for rel in raw_releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft"):
            continue

        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue

        raw_ts = rel.get("published_at") or rel.get("created_at") or ""
        rel_date = extract_date(raw_ts)
        rel_iso = normalize_iso_timestamp(raw_ts)

        host_by_variant: dict[str, dict[str, Any]] = {}
        guest_by_variant: dict[str, dict[str, Any]] = {}

        assets = rel.get("assets") or []
        if not isinstance(assets, list):
            continue

        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip()
            url = str(asset.get("browser_download_url") or "").strip()
            if not name or not url:
                continue

            classified = classify_turnip_asset(name, tag)
            if classified is None:
                continue
            side, variant = classified

            sha256 = normalize_sha256(asset.get("digest"))
            size = int(asset.get("size") or 0)
            if not sha256 and download_fallback:
                sha256, dl_size = compute_url_sha256(url, token=token)
                if size <= 0:
                    size = dl_size

            slug = variant_slug(variant)
            entry: dict[str, Any] = {
                "variant": variant,
                "slug": slug,
                "name": name,
                "url": url,
                "sha256": sha256,
                "size": size,
            }
            if side == "guest":
                entry["flakeAttr"] = f"turnip-{slug}"
                entry["openglDriverAttr"] = f"opengl-driver-turnip-{slug}"
                guest_by_variant.setdefault(variant, entry)
            else:
                host_by_variant.setdefault(variant, entry)
            discovered_variants.add(variant)

        if not host_by_variant and not guest_by_variant:
            continue

        if rel_iso and not newest_published_iso:
            newest_published_iso = rel_iso

        host_list = sorted(host_by_variant.values(), key=lambda a: variant_rank(a["variant"]))
        guest_list = sorted(guest_by_variant.values(), key=lambda a: variant_rank(a["variant"]))

        releases_out.append(
            {
                "tag": tag,
                "date": rel_date,
                "host": host_list,
                "guest": guest_list,
            }
        )
        if len(releases_out) >= max_releases:
            break

    # Build ordered variants map: canonical variants first, then any newly discovered ones.
    all_variants: list[str] = list(KNOWN_VARIANT_ORDER)
    for v in sorted(discovered_variants, key=variant_rank):
        if v not in all_variants:
            all_variants.append(v)

    variants_map: dict[str, dict[str, Any]] = {
        v: build_variant_metadata(v) for v in all_variants
    }

    # Build latest map: newest release containing host/guest assets per variant.
    latest_map: dict[str, dict[str, Any]] = {}
    for v in all_variants:
        latest_host: dict[str, Any] | None = None
        latest_guest: dict[str, Any] | None = None
        for rel in releases_out:
            if latest_host is None:
                for a in rel["host"]:
                    if a["variant"] == v:
                        latest_host = {
                            "name": a["name"],
                            "url": a["url"],
                            "sha256": a["sha256"],
                            "size": a["size"],
                            "tag": rel["tag"],
                            "date": rel["date"],
                        }
                        break
            if latest_guest is None:
                for a in rel["guest"]:
                    if a["variant"] == v:
                        latest_guest = {
                            "name": a["name"],
                            "url": a["url"],
                            "sha256": a["sha256"],
                            "size": a["size"],
                            "tag": rel["tag"],
                            "date": rel["date"],
                        }
                        break
            if latest_host is not None and latest_guest is not None:
                break

        if latest_host is None and latest_guest is None:
            continue

        primary = latest_guest if latest_guest is not None else latest_host
        assert primary is not None
        meta = variants_map[v]
        latest_map[v] = {
            "tag": primary["tag"],
            "date": primary["date"],
            "slug": meta["slug"],
            "flakeAttr": meta["flakeAttr"],
            "openglDriverAttr": meta["openglDriverAttr"],
            "host": latest_host,
            "guest": latest_guest,
        }

    panvk_family, panvk_newest_iso = build_panvk_family(
        panvk_releases if panvk_releases is not None else [],
        upstream_repo=panvk_repo,
        max_releases=max_panvk_releases,
        download_fallback=download_fallback,
        token=token,
    )
    panvk_family = apply_panvk_hotfix(panvk_family, panvk_hotfix)
    if panvk_hotfix is not None and panvk_hotfix.get("active") is True:
        hotfix_iso = f"{panvk_hotfix['date']}T00:00:00Z"
        if not panvk_newest_iso or hotfix_iso > panvk_newest_iso:
            panvk_newest_iso = hotfix_iso
    if panvk_newest_iso and (not newest_published_iso or panvk_newest_iso > newest_published_iso):
        newest_published_iso = panvk_newest_iso

    # Keep generatedAt deterministic/stable when release data has not changed.
    default_ts = newest_published_iso or fallback_generated_at or (
        _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    candidate: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "catalogRevision": CATALOG_REVISION,
        "upstreamRepo": upstream_repo,
        "generatedAt": default_ts,
        "variants": variants_map,
        "deviceRules": DEVICE_RULES,
        "latest": latest_map,
        "releases": releases_out,
        "families": {
            PANVK_FAMILY_ID: panvk_family,
        },
    }

    if existing_catalog is not None and catalog_data_equal(existing_catalog, candidate):
        prev_ts = existing_catalog.get("generatedAt")
        if isinstance(prev_ts, str) and prev_ts:
            candidate["generatedAt"] = prev_ts

    return candidate


def catalog_data_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Compare two catalog dicts ignoring the generatedAt timestamp."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    a_copy = {k: v for k, v in a.items() if k != "generatedAt"}
    b_copy = {k: v for k, v in b.items() if k != "generatedAt"}
    return a_copy == b_copy


def format_catalog_json(catalog: dict[str, Any]) -> str:
    """Serialize catalog to deterministic pretty-printed UTF-8 JSON with trailing newline."""
    return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update Oronix static GPU driver catalog (drivers/drivers.json)."
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_UPSTREAM_REPO,
        help=f"Upstream Turnip GitHub owner/repo (default: {DEFAULT_UPSTREAM_REPO})",
    )
    parser.add_argument(
        "--panvk-repo",
        default=DEFAULT_PANVK_REPO,
        help=f"Upstream PanVK GitHub owner/repo (default: {DEFAULT_PANVK_REPO})",
    )
    parser.add_argument(
        "--max-releases",
        type=int,
        default=DEFAULT_MAX_RELEASES,
        help=f"Maximum number of Turnip releases to include (default: {DEFAULT_MAX_RELEASES})",
    )
    parser.add_argument(
        "--max-panvk-releases",
        type=int,
        default=DEFAULT_MAX_PANVK_RELEASES,
        help=f"Maximum number of PanVK releases to include (default: {DEFAULT_MAX_PANVK_RELEASES})",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        default=None,
        help="Read Turnip GitHub Releases JSON array from a local file instead of the network",
    )
    parser.add_argument(
        "--panvk-input-file",
        type=Path,
        default=None,
        help="Read PanVK GitHub Releases JSON array from a local file instead of the network",
    )
    parser.add_argument(
        "--panvk-hotfix",
        type=str,
        default=None,
        help=(
            f"Path to declarative PanVK hotfix JSON (default: panvk-hotfix.json alongside --output, "
            f"e.g. {DEFAULT_PANVK_HOTFIX}, when present; pass '' or --no-panvk-hotfix to disable)"
        ),
    )
    parser.add_argument(
        "--no-panvk-hotfix",
        action="store_true",
        help="Disable applying any PanVK hotfix overlay JSON",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(DEFAULT_OUTPUT),
        help=f"Output catalog path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether output is up to date without writing; exit 1 if changes needed",
    )
    parser.add_argument(
        "--no-download-fallback",
        action="store_true",
        help="Do not download assets to compute SHA-256 when GitHub API digest is absent",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None

    if args.input_file is not None:
        raw_releases = json.loads(args.input_file.read_text(encoding="utf-8"))
        if not isinstance(raw_releases, list):
            print("Error: --input-file must contain a JSON array of releases", file=sys.stderr)
            return 2
    else:
        try:
            raw_releases = fetch_github_releases(args.repo, args.max_releases, token=token)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"Error fetching releases from {args.repo}: {exc}", file=sys.stderr)
            return 1

    if args.panvk_input_file is not None:
        panvk_releases = json.loads(args.panvk_input_file.read_text(encoding="utf-8"))
        if not isinstance(panvk_releases, list):
            print("Error: --panvk-input-file must contain a JSON array of releases", file=sys.stderr)
            return 2
    elif args.input_file is not None:
        # Offline Turnip-only invocation: never reach out to the network for PanVK.
        panvk_releases = []
    else:
        try:
            panvk_releases = fetch_github_releases(
                args.panvk_repo, args.max_panvk_releases, token=token
            )
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"Error fetching releases from {args.panvk_repo}: {exc}", file=sys.stderr)
            return 1

    panvk_hotfix: dict[str, Any] | None = None
    if not args.no_panvk_hotfix:
        if args.panvk_hotfix is not None:
            if args.panvk_hotfix != "":
                try:
                    panvk_hotfix = load_panvk_hotfix(args.panvk_hotfix)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    print(f"Error loading PanVK hotfix {args.panvk_hotfix}: {exc}", file=sys.stderr)
                    return 2
        else:
            default_hotfix_path = args.output.parent / Path(DEFAULT_PANVK_HOTFIX).name
            if default_hotfix_path.is_file():
                try:
                    panvk_hotfix = load_panvk_hotfix(default_hotfix_path)
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    print(f"Error loading PanVK hotfix {default_hotfix_path}: {exc}", file=sys.stderr)
                    return 2

    existing_catalog: dict[str, Any] | None = None
    existing_text: str | None = None
    if args.output.is_file():
        try:
            existing_text = args.output.read_text(encoding="utf-8")
            existing_catalog = json.loads(existing_text)
        except (OSError, json.JSONDecodeError):
            existing_catalog = None
            existing_text = None

    try:
        catalog = build_catalog(
            raw_releases,
            upstream_repo=args.repo,
            max_releases=args.max_releases,
            panvk_releases=panvk_releases,
            panvk_repo=args.panvk_repo,
            max_panvk_releases=args.max_panvk_releases,
            panvk_hotfix=panvk_hotfix,
            download_fallback=not args.no_download_fallback,
            token=token,
            existing_catalog=existing_catalog,
        )
    except ValueError as exc:
        print(f"Error building driver catalog: {exc}", file=sys.stderr)
        return 2
    rendered = format_catalog_json(catalog)

    panvk_count = len(catalog.get("families", {}).get(PANVK_FAMILY_ID, {}).get("releases", []))
    summary = (
        f"{len(catalog['releases'])} Turnip releases, {len(catalog['latest'])} Turnip variants, "
        f"{panvk_count} PanVK releases"
    )

    if args.check:
        if existing_catalog is None or existing_text != rendered:
            print(f"{args.output} is out of date.", file=sys.stderr)
            return 1
        print(f"{args.output} is up to date ({summary}).")
        return 0

    if existing_text == rendered:
        print(f"{args.output} unchanged ({summary}).")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = args.output.with_suffix(args.output.suffix + ".tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    tmp_path.replace(args.output)
    print(f"Wrote {args.output} ({summary}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
