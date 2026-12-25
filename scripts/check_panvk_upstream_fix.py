#!/usr/bin/env python3
"""Verify whether upstream PanVK has fixed the sync_file FD leak and plan switchback.

Pure Python 3 standard library implementation (zero third-party dependencies).
Supports offline testing via injectable fetcher callables.
"""

from __future__ import annotations

import argparse
import copy
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import update_drivers as ud  # noqa: E402

USER_AGENT = "oronix-packages-panvk-verifier/1.0"
DEFAULT_HOTFIX_PATH = "drivers/panvk-hotfix.json"

FIXED_RODATA_MARKER = b"sync_file duplication failed: %m"
UNFIXED_RODATA_MARKER = b"dup() failed: %m"

_VERSION_RE = re.compile(
    r"(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.(\d+))?(?:[-.]r(\d+)|\.(\d+))?",
    re.IGNORECASE,
)
_PATCH_CANDIDATE_TOKENS: tuple[str, ...] = (
    "physical-device",
    "physical_device",
    "core-device",
    "core_device",
    "sync-file",
    "sync_file",
    "syncfd",
    "sync-fd",
    "close-imported",
    "close_imported",
    "waiter",
    "cpu-sync",
    "cpu_sync",
    "fd-leak",
    "fd_leak",
)
_WAITER_CLEANUP_RE = re.compile(r"\bkbase_sync_file_waiter_(?:free|destroy)\s*\(")
_WAIT_ONE_DEF_RE = re.compile(r"^(?:static\s+VkResult\s+)?kbase_cpu_sync_wait_one\s*\(")
_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$")
_BRANCH_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")

JsonFetcher = Callable[[str], Any]
TextFetcher = Callable[[str], str]
BytesFetcher = Callable[[str], bytes]


def _github_headers(token: str | None = None, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def make_http_fetchers(
    token: str | None = None,
) -> tuple[JsonFetcher, TextFetcher, BytesFetcher]:
    """Create default urllib-based JSON/text/bytes fetchers with 5xx retry."""

    def _open_with_retry(req: urllib.request.Request, timeout: int) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def fetch_json(url: str) -> Any:
        headers = _github_headers(token) if url.startswith("https://api.github.com/") else {"User-Agent": USER_AGENT}
        req = urllib.request.Request(url, headers=headers)
        return json.loads(_open_with_retry(req, timeout=30).decode("utf-8"))

    def fetch_text(url: str) -> str:
        headers = _github_headers(token) if url.startswith("https://api.github.com/") else {"User-Agent": USER_AGENT}
        req = urllib.request.Request(url, headers=headers)
        return _open_with_retry(req, timeout=30).decode("utf-8", errors="replace")

    def fetch_bytes(url: str) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        if token and url.startswith("https://api.github.com/"):
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        return _open_with_retry(req, timeout=120)

    return fetch_json, fetch_text, fetch_bytes


def parse_panvk_version(tag: str) -> tuple[int, int, int, int] | None:
    """Parse a PanVK release tag (e.g. panvk-kbase-v27.0.0) into a comparable tuple."""
    if not tag or not isinstance(tag, str):
        return None
    m = _VERSION_RE.search(tag.strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    rev = int(m.group(4) or m.group(5) or 0)
    return (major, minor, patch, rev)


def compare_panvk_tags(candidate_tag: str, base_tag: str) -> int | None:
    """Compare candidate_tag against base_tag.

    Returns -1 if candidate < base, 0 if equal, 1 if candidate > base, or None if incomparable.
    """
    if candidate_tag.strip() == base_tag.strip():
        return 0
    v_cand = parse_panvk_version(candidate_tag)
    v_base = parse_panvk_version(base_tag)
    if v_cand is None or v_base is None:
        return None
    if v_cand < v_base:
        return -1
    if v_cand > v_base:
        return 1
    return 0


def sanitize_branch_token(tag: str) -> str:
    cleaned = _BRANCH_SAFE_RE.sub("-", tag.strip()).strip("-.")
    return cleaned or "upstream"


def is_candidate_patch_path(path: str) -> bool:
    """Return True if a repo tree path under patches/ likely touches panvk_physical_device.c."""
    if not path.startswith("patches/") or not path.endswith(".patch"):
        return False
    lower = path.lower()
    return any(tok in lower for tok in _PATCH_CANDIDATE_TOKENS)


def check_pr_ancestry(
    repo: str,
    tracking_pr: int | None,
    release_tag: str,
    fetch_json: JsonFetcher,
) -> dict[str, Any]:
    """Layer 1: Verify tracking PR is merged and its merge commit is an ancestor of release_tag."""
    if not tracking_pr:
        return {
            "checked": False,
            "passed": False,
            "merged": False,
            "merge_commit_sha": None,
            "compare_status": None,
            "reason": "No trackingPr configured",
        }

    pr_url = f"https://api.github.com/repos/{repo}/pulls/{tracking_pr}"
    try:
        pr_data = fetch_json(pr_url)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {
            "checked": True,
            "passed": False,
            "merged": False,
            "merge_commit_sha": None,
            "compare_status": None,
            "reason": f"Failed to fetch PR #{tracking_pr}: {exc}",
        }

    if not isinstance(pr_data, dict):
        return {
            "checked": True,
            "passed": False,
            "merged": False,
            "merge_commit_sha": None,
            "compare_status": None,
            "reason": f"Unexpected PR #{tracking_pr} payload type: {type(pr_data).__name__}",
        }

    merged = pr_data.get("merged") is True
    merge_sha = str(pr_data.get("merge_commit_sha") or "").strip()
    pr_state = str(pr_data.get("state") or "unknown")
    if not merged or not merge_sha:
        return {
            "checked": True,
            "passed": False,
            "merged": False,
            "pr_state": pr_state,
            "merge_commit_sha": merge_sha or None,
            "compare_status": None,
            "reason": f"PR #{tracking_pr} is not merged (state={pr_state})",
        }

    base_ref = urllib.parse.quote(merge_sha, safe="")
    head_ref = urllib.parse.quote(release_tag, safe="")
    cmp_url = f"https://api.github.com/repos/{repo}/compare/{base_ref}...{head_ref}"
    try:
        cmp_data = fetch_json(cmp_url)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {
            "checked": True,
            "passed": False,
            "merged": True,
            "merge_commit_sha": merge_sha,
            "compare_status": None,
            "reason": f"Failed to compare {merge_sha[:12]}...{release_tag}: {exc}",
        }

    status = str(cmp_data.get("status") or "") if isinstance(cmp_data, dict) else ""
    passed = status in ("ahead", "identical")
    return {
        "checked": True,
        "passed": passed,
        "merged": True,
        "merge_commit_sha": merge_sha,
        "compare_status": status or None,
        "reason": (
            f"PR #{tracking_pr} merge commit {merge_sha[:12]} is an ancestor of {release_tag} (status={status})"
            if passed
            else f"PR #{tracking_pr} merge commit {merge_sha[:12]} is NOT an ancestor of {release_tag} (status={status or 'unknown'})"
        ),
    }


def _iter_physical_device_sections(patch_text: str) -> list[str]:
    """Extract diff sections touching panvk_physical_device.c (or whole text if raw hunk-only)."""
    if "diff --git " not in patch_text:
        if "panvk_physical_device.c" in patch_text or "kbase_cpu_sync_" in patch_text:
            return [patch_text]
        return []

    sections: list[str] = []
    parts = re.split(r"(?m)(?=^diff --git )", patch_text)
    for part in parts:
        if not part.startswith("diff --git "):
            continue
        header_line = part.splitlines()[0]
        if "panvk_physical_device.c" in header_line:
            sections.append(part)
    return sections


def analyze_patch_for_sync_file_fix(patch_text: str) -> dict[str, Any]:
    """Analyze a unified diff patch for evidence of the sync_file FD leak fix.

    Detects:
      1. wait_one_waiter_free: kbase_sync_file_waiter_free/destroy added inside kbase_cpu_sync_wait_one body.
      2. hunk_wait_return_waiter_free: incremental modification hunk touching kbase_cpu_sync_wait_one /
         wait(data, targets / KBASE_CPU_SYNC_WAITING context that adds waiter cleanup.
      3. f_dupfd_cloexec: F_DUPFD_CLOEXEC added in panvk_physical_device.c.
      4. sync_file_dup_msg: 'sync_file duplication failed: %m' added in panvk_physical_device.c.
    """
    signals = {
        "wait_one_waiter_free": False,
        "hunk_wait_return_waiter_free": False,
        "f_dupfd_cloexec": False,
        "sync_file_dup_msg": False,
    }

    sections = _iter_physical_device_sections(patch_text)
    if not sections:
        return {"matched": False, "signals": signals}

    for section in sections:
        lines = section.splitlines()

        # Pass 1: Track kbase_cpu_sync_wait_one function body across post-patch lines ('+' or ' ').
        in_wait_one_sig = False
        in_wait_one_body = False
        brace_depth = 0
        for raw_line in lines:
            if raw_line.startswith(("diff --git ", "--- ", "+++ ", "@@ ")):
                in_wait_one_sig = False
                in_wait_one_body = False
                brace_depth = 0
                continue
            if raw_line.startswith("-"):
                continue

            is_added = raw_line.startswith("+")
            code_line = raw_line[1:] if raw_line[:1] in ("+", " ") else raw_line

            if is_added:
                if "F_DUPFD_CLOEXEC" in code_line:
                    signals["f_dupfd_cloexec"] = True
                if "sync_file duplication failed: %m" in code_line:
                    signals["sync_file_dup_msg"] = True

            if not in_wait_one_sig and not in_wait_one_body:
                if _WAIT_ONE_DEF_RE.match(code_line):
                    in_wait_one_sig = True
                    if "{" in code_line:
                        in_wait_one_sig = False
                        in_wait_one_body = True
                        brace_depth = code_line.count("{") - code_line.count("}")
                    elif ";" in code_line:
                        in_wait_one_sig = False
                continue

            if in_wait_one_sig:
                if "{" in code_line:
                    in_wait_one_sig = False
                    in_wait_one_body = True
                    brace_depth = code_line.count("{") - code_line.count("}")
                    if is_added and _WAITER_CLEANUP_RE.search(code_line):
                        signals["wait_one_waiter_free"] = True
                elif ";" in code_line:
                    in_wait_one_sig = False
                continue

            if in_wait_one_body:
                if is_added and _WAITER_CLEANUP_RE.search(code_line):
                    signals["wait_one_waiter_free"] = True
                brace_depth += code_line.count("{") - code_line.count("}")
                if brace_depth <= 0:
                    in_wait_one_body = False
                    brace_depth = 0

        # Pass 2: Incremental hunk check (catches separate patches like PR #66 where @@ omits function name).
        hunk_has_wait_context = False
        hunk_has_added_cleanup = False
        in_hunk = False

        def _flush_hunk() -> None:
            if hunk_has_wait_context and hunk_has_added_cleanup:
                signals["hunk_wait_return_waiter_free"] = True

        for raw_line in lines:
            m_hunk = _HUNK_HEADER_RE.match(raw_line)
            if m_hunk:
                _flush_hunk()
                in_hunk = True
                hunk_tail = m_hunk.group(5) or ""
                hunk_has_wait_context = "kbase_cpu_sync_wait_one" in hunk_tail
                hunk_has_added_cleanup = False
                continue

            if not in_hunk:
                continue

            if raw_line.startswith(" "):
                if (
                    "wait(data, targets" in raw_line
                    or "KBASE_CPU_SYNC_WAITING" in raw_line
                    or "kbase_cpu_sync_wait_one" in raw_line
                ):
                    hunk_has_wait_context = True
            elif raw_line.startswith("+") and not raw_line.startswith("+++"):
                if _WAITER_CLEANUP_RE.search(raw_line):
                    hunk_has_added_cleanup = True

        _flush_hunk()

    matched = any(signals.values())
    return {"matched": matched, "signals": signals}


def check_patch_tree_fix(
    repo: str,
    release_tag: str,
    fetch_json: JsonFetcher,
    fetch_text: TextFetcher,
) -> dict[str, Any]:
    """Layer 2: Inspect patches/ tree at release_tag for the sync_file FD leak fix."""
    ref_enc = urllib.parse.quote(release_tag, safe="")
    tree_url = f"https://api.github.com/repos/{repo}/git/trees/{ref_enc}?recursive=1"
    try:
        tree_data = fetch_json(tree_url)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {
            "checked": True,
            "passed": False,
            "inspected_files": [],
            "matched_files": [],
            "signals": {
                "wait_one_waiter_free": False,
                "hunk_wait_return_waiter_free": False,
                "f_dupfd_cloexec": False,
                "sync_file_dup_msg": False,
            },
            "reason": f"Failed to fetch git tree for {release_tag}: {exc}",
        }

    entries = tree_data.get("tree") if isinstance(tree_data, dict) else None
    if not isinstance(entries, list):
        return {
            "checked": True,
            "passed": False,
            "inspected_files": [],
            "matched_files": [],
            "signals": {
                "wait_one_waiter_free": False,
                "hunk_wait_return_waiter_free": False,
                "f_dupfd_cloexec": False,
                "sync_file_dup_msg": False,
            },
            "reason": f"Unexpected git tree payload for {release_tag}",
        }

    candidate_paths = sorted(
        str(item["path"])
        for item in entries
        if isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and item.get("type", "blob") == "blob"
        and is_candidate_patch_path(item["path"])
    )

    inspected: list[str] = []
    matched_files: list[str] = []
    combined_signals = {
        "wait_one_waiter_free": False,
        "hunk_wait_return_waiter_free": False,
        "f_dupfd_cloexec": False,
        "sync_file_dup_msg": False,
    }
    fetch_errors: list[str] = []

    for rel_path in candidate_paths:
        path_enc = urllib.parse.quote(rel_path, safe="/")
        raw_url = f"https://raw.githubusercontent.com/{repo}/{ref_enc}/{path_enc}"
        try:
            patch_text = fetch_text(raw_url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            fetch_errors.append(f"{rel_path}: {exc}")
            continue

        inspected.append(rel_path)
        analysis = analyze_patch_for_sync_file_fix(patch_text)
        if analysis["matched"]:
            matched_files.append(rel_path)
            for k, v in analysis["signals"].items():
                if v:
                    combined_signals[k] = True

    passed = bool(matched_files)
    if passed:
        active_sigs = [k for k, v in combined_signals.items() if v]
        reason = f"Found sync_file fix signals {active_sigs} in {matched_files}"
    elif fetch_errors and not inspected:
        reason = f"Failed to download candidate patches: {'; '.join(fetch_errors)}"
    else:
        reason = f"Inspected {len(inspected)} candidate patch(es) at {release_tag}; no sync_file FD leak fix found"

    result: dict[str, Any] = {
        "checked": True,
        "passed": passed,
        "inspected_files": inspected,
        "matched_files": matched_files,
        "signals": combined_signals,
        "reason": reason,
    }
    if fetch_errors:
        result["fetch_errors"] = fetch_errors
    return result


def verify_binary_zip_bytes(zip_bytes: bytes) -> dict[str, Any]:
    """Inspect libvulkan_panfrost.so inside a zip archive for sync_file .rodata strings."""
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            so_member = None
            for info in zf.infolist():
                if info.is_dir():
                    continue
                base = Path(info.filename).name
                if base == "libvulkan_panfrost.so" or (
                    base.startswith("libvulkan_panfrost") and base.endswith(".so")
                ):
                    so_member = info.filename
                    break
            if so_member is None:
                return {
                    "status": "inconclusive",
                    "passed": False,
                    "member": None,
                    "has_fixed_marker": False,
                    "has_unfixed_marker": False,
                    "reason": "libvulkan_panfrost.so not found in archive",
                }
            so_bytes = zf.read(so_member)
    except (zipfile.BadZipFile, OSError) as exc:
        return {
            "status": "inconclusive",
            "passed": False,
            "member": None,
            "has_fixed_marker": False,
            "has_unfixed_marker": False,
            "reason": f"Failed to read zip archive: {exc}",
        }

    has_fixed = FIXED_RODATA_MARKER in so_bytes
    has_unfixed = UNFIXED_RODATA_MARKER in so_bytes
    if has_fixed and not has_unfixed:
        status = "fixed"
        passed = True
        reason = "Binary contains fixed marker 'sync_file duplication failed: %m' and lacks 'dup() failed: %m'"
    elif has_unfixed and not has_fixed:
        status = "unfixed"
        passed = False
        reason = "Binary still contains unfixed marker 'dup() failed: %m' and lacks 'sync_file duplication failed: %m'"
    else:
        status = "inconclusive"
        passed = False
        reason = (
            f"Binary markers inconclusive (has_fixed={has_fixed}, has_unfixed={has_unfixed})"
        )

    return {
        "status": status,
        "passed": passed,
        "member": so_member,
        "has_fixed_marker": has_fixed,
        "has_unfixed_marker": has_unfixed,
        "reason": reason,
    }


def check_release_assets_and_binary(
    release: dict[str, Any],
    *,
    verify_binary: bool = False,
    fetch_bytes: BytesFetcher | None = None,
) -> dict[str, Any]:
    """Layer 3: Classify PanVK host/guest assets and optionally scan binary .rodata."""
    tag = str(release.get("tag_name") or "").strip()
    host_asset: dict[str, Any] | None = None
    guest_asset: dict[str, Any] | None = None

    for asset in release.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        classified = ud.classify_panvk_asset(name, tag)
        if classified is None:
            continue
        side, _variant = classified
        summary = {
            "name": name,
            "url": url,
            "size": int(asset.get("size") or 0),
            "sha256": ud.normalize_sha256(asset.get("digest")),
        }
        if side == "host" and host_asset is None:
            host_asset = summary
        elif side == "guest" and guest_asset is None:
            guest_asset = summary

    binary_results: dict[str, Any] = {}
    binary_status = "skipped"

    if verify_binary and fetch_bytes is not None:
        checked_statuses: list[str] = []
        for side_name, asset_info in (("host", host_asset), ("guest", guest_asset)):
            if asset_info is None:
                continue
            try:
                blob = fetch_bytes(asset_info["url"])
                res = verify_binary_zip_bytes(blob)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                res = {
                    "status": "inconclusive",
                    "passed": False,
                    "member": None,
                    "has_fixed_marker": False,
                    "has_unfixed_marker": False,
                    "reason": f"Failed to download {asset_info['name']}: {exc}",
                }
            res["asset_name"] = asset_info["name"]
            binary_results[side_name] = res
            checked_statuses.append(res["status"])

        if not checked_statuses:
            binary_status = "skipped"
        elif any(st == "unfixed" for st in checked_statuses):
            binary_status = "unfixed"
        elif all(st == "fixed" for st in checked_statuses):
            binary_status = "fixed"
        else:
            binary_status = "inconclusive"

    return {
        "host_asset": host_asset,
        "guest_asset": guest_asset,
        "binary_checked": bool(binary_results),
        "binary_status": binary_status,
        "binary": binary_results,
    }


def _select_newest_stable_release(releases: list[dict[str, Any]]) -> dict[str, Any] | None:
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or ud.is_panvk_prerelease(rel):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        return rel
    return None


def _format_evidence_markdown(
    *,
    repo: str,
    tracking_pr: int | None,
    upstream_tag: str,
    upstream_url: str,
    layer1: dict[str, Any],
    layer2: dict[str, Any],
    layer3: dict[str, Any],
) -> str:
    host_desc = layer3["host_asset"]["name"] if layer3.get("host_asset") else "missing"
    guest_desc = layer3["guest_asset"]["name"] if layer3.get("guest_asset") else "missing"
    pr_label = f"`{repo}#{tracking_pr}`" if tracking_pr else "none"
    lines = [
        f"- **Upstream release**: [{upstream_tag}]({upstream_url})",
        f"- **Layer 1 (PR ancestry {pr_label})**: {'PASS' if layer1.get('passed') else 'FAIL'} — {layer1.get('reason')}",
        f"- **Layer 2 (Patch tree scan)**: {'PASS' if layer2.get('passed') else 'FAIL'} — {layer2.get('reason')}",
        f"- **Layer 3 (Assets & binary `.rodata`)**: host=`{host_desc}`, guest=`{guest_desc}`, binary=`{layer3.get('binary_status', 'skipped')}`",
    ]
    for side, bres in (layer3.get("binary") or {}).items():
        lines.append(
            f"  - `{side}` (`{bres.get('asset_name')}`): `{bres.get('status')}` — {bres.get('reason')}"
        )
    return "\n".join(lines)


def evaluate_switchback(
    hotfix: dict[str, Any] | None,
    releases: list[dict[str, Any]],
    *,
    fetch_json: JsonFetcher,
    fetch_text: TextFetcher,
    fetch_bytes: BytesFetcher | None = None,
    verify_binary: bool = False,
) -> dict[str, Any]:
    """Evaluate upstream PanVK releases against the active hotfix overlay."""
    if hotfix is None or hotfix.get("active") is not True:
        return {
            "action": "noop",
            "reason": "PanVK hotfix overlay is inactive.",
            "verified_fixed": False,
            "upstream_tag": None,
            "branch_name": None,
            "issue_title": None,
            "issue_body": None,
            "pr_title": None,
            "pr_body": None,
            "updated_hotfix": None,
            "layers": {},
        }

    ud.validate_panvk_hotfix(hotfix)
    repo = hotfix["upstreamRepo"]
    base_tag = hotfix["baseUpstreamTag"]
    hotfix_tag = hotfix["hotfixTag"]
    hotfix_date = hotfix["date"]
    tracking_pr = hotfix.get("trackingPr")

    release = _select_newest_stable_release(releases)
    if release is None:
        return {
            "action": "noop",
            "reason": f"No stable upstream releases found in {repo}.",
            "verified_fixed": False,
            "upstream_repo": repo,
            "base_upstream_tag": base_tag,
            "hotfix_tag": hotfix_tag,
            "upstream_tag": None,
            "branch_name": None,
            "issue_title": None,
            "issue_body": None,
            "pr_title": None,
            "pr_body": None,
            "updated_hotfix": None,
            "layers": {},
        }

    upstream_tag = str(release.get("tag_name") or "").strip()
    raw_ts = release.get("published_at") or release.get("created_at") or ""
    upstream_date = ud.extract_date(raw_ts)
    upstream_url = str(release.get("html_url") or f"https://github.com/{repo}/releases/tag/{upstream_tag}")

    tag_cmp = compare_panvk_tags(upstream_tag, base_tag)
    if tag_cmp == -1:
        return {
            "action": "noop",
            "reason": (
                f"Latest stable upstream release {upstream_tag} is older than "
                f"baseUpstreamTag {base_tag}."
            ),
            "verified_fixed": False,
            "upstream_repo": repo,
            "base_upstream_tag": base_tag,
            "hotfix_tag": hotfix_tag,
            "upstream_tag": upstream_tag,
            "upstream_date": upstream_date,
            "upstream_url": upstream_url,
            "branch_name": None,
            "issue_title": None,
            "issue_body": None,
            "pr_title": None,
            "pr_body": None,
            "updated_hotfix": None,
            "layers": {},
        }

    layer1 = check_pr_ancestry(repo, tracking_pr, upstream_tag, fetch_json)
    layer2 = check_patch_tree_fix(repo, upstream_tag, fetch_json, fetch_text)
    layer3 = check_release_assets_and_binary(
        release,
        verify_binary=verify_binary,
        fetch_bytes=fetch_bytes,
    )

    l1_passed = bool(layer1.get("passed"))
    l2_passed = bool(layer2.get("passed"))
    l2_signals = layer2.get("signals") or {}
    l2_expects_cloexec = bool(
        l2_signals.get("f_dupfd_cloexec") or l2_signals.get("sync_file_dup_msg")
    )
    b_status = str(layer3.get("binary_status") or "skipped")
    binary_positive = b_status == "fixed"
    # If PR #66 or F_DUPFD_CLOEXEC was expected (or neither L1/L2 passed), an unfixed binary contradicts.
    binary_contradicts = b_status == "unfixed" and (l1_passed or l2_expects_cloexec or not l2_passed)
    verified_fixed = (l1_passed or l2_passed or binary_positive) and not binary_contradicts

    layers_summary = {
        "layer1": layer1,
        "layer2": layer2,
        "layer3": layer3,
    }
    evidence_md = _format_evidence_markdown(
        repo=repo,
        tracking_pr=tracking_pr,
        upstream_tag=upstream_tag,
        upstream_url=upstream_url,
        layer1=layer1,
        layer2=layer2,
        layer3=layer3,
    )

    base_result: dict[str, Any] = {
        "upstream_repo": repo,
        "base_upstream_tag": base_tag,
        "hotfix_tag": hotfix_tag,
        "upstream_tag": upstream_tag,
        "upstream_date": upstream_date,
        "upstream_url": upstream_url,
        "verified_fixed": verified_fixed,
        "layers": layers_summary,
        "branch_name": None,
        "issue_title": None,
        "issue_body": None,
        "pr_title": None,
        "pr_body": None,
        "updated_hotfix": None,
    }

    if not verified_fixed:
        # Ignore already-known unfixed baseUpstreamTag published on or before the hotfix date.
        if tag_cmp == 0 and not (upstream_date and hotfix_date and upstream_date > hotfix_date):
            return {
                **base_result,
                "action": "noop",
                "reason": (
                    f"Upstream release {upstream_tag} matches baseUpstreamTag {base_tag} "
                    f"(published {upstream_date or 'unknown'} <= hotfix date {hotfix_date}) and is not yet fixed."
                ),
            }

        action = "warn_unfixed_release"
        marker = f"<!-- panvk-hotfix-event:{action}:{upstream_tag} -->"
        issue_title = f"[PanVK Hotfix] Upstream {upstream_tag} still missing sync_file FD leak fix"
        issue_body = (
            f"@qrzbing Upstream `{repo}` published stable release **{upstream_tag}** "
            f"({upstream_date or 'date unknown'}), but the 3-layer verifier did **not** confirm "
            f"that the `sync_file` FD leak in `kbase_cpu_sync_wait_one` is fixed.\n\n"
            f"Oronix will **keep serving hotfix `{hotfix_tag}`** and will NOT switch back automatically.\n\n"
            f"### Verification Evidence\n"
            f"{evidence_md}\n\n"
            f"### Recommended Next Steps\n"
            f"1. Inspect the upstream release notes / patches for `{upstream_tag}`.\n"
            f"2. If we want to rebase our hotfix onto `{upstream_tag}`, trigger `build-panvk-hotfix.yml` "
            f"(workflow_dispatch) targeting `{upstream_tag}` and update `drivers/panvk-hotfix.json`.\n\n"
            f"{marker}\n"
        )
        return {
            **base_result,
            "action": action,
            "reason": (
                f"Upstream release {upstream_tag} is newer than or newly published for "
                f"{base_tag}, but sync_file FD leak fix is NOT verified."
            ),
            "issue_title": issue_title,
            "issue_body": issue_body,
        }

    # Upstream fix IS verified — determine full vs host-only switchback vs missing guest.
    sides = hotfix["sides"]
    host_overridden = sides.get("host") is not None
    guest_overridden = sides.get("guest") is not None
    has_host_asset = layer3.get("host_asset") is not None
    has_guest_asset = layer3.get("guest_asset") is not None

    all_overridden_available = (
        (not host_overridden or has_host_asset) and (not guest_overridden or has_guest_asset)
    )
    branch_name = f"chore/panvk-switchback-{sanitize_branch_token(upstream_tag)}"

    if all_overridden_available:
        updated_hotfix = copy.deepcopy(hotfix)
        updated_hotfix["active"] = False
        updated_hotfix["sides"] = {"host": None, "guest": None}
        updated_hotfix["resolvedByUpstreamTag"] = upstream_tag

        pr_title = f"chore(panvk): switch back to upstream {upstream_tag}"
        pr_body = (
            f"Automated PanVK hotfix **full switchback** to upstream `{repo}` release **{upstream_tag}**.\n\n"
            f"All overridden sides (`host` and/or `guest`) are available upstream and the `sync_file` FD leak fix "
            f"passed automated verification.\n\n"
            f"### Verification Evidence\n"
            f"{evidence_md}\n\n"
            f"### What This PR Changes\n"
            f"- Sets `drivers/panvk-hotfix.json` `active: false`, clears `sides.host` & `sides.guest`, "
            f"and records `resolvedByUpstreamTag: \"{upstream_tag}\"`.\n"
            f"- Regenerates `drivers/drivers.json` and `store/index.json` pointing to upstream `{upstream_tag}`.\n"
            f"- Preserves `families.panvk.upstreamRepo = \"{repo}\"` so Oronix clients surface the update automatically.\n\n"
            f"cc @qrzbing\n"
        )
        return {
            **base_result,
            "action": "switchback_full",
            "reason": f"Upstream {upstream_tag} verified fixed with all required assets; ready for full switchback.",
            "branch_name": branch_name,
            "pr_title": pr_title,
            "pr_body": pr_body,
            "updated_hotfix": updated_hotfix,
        }

    if host_overridden and has_host_asset and guest_overridden and not has_guest_asset:
        updated_hotfix = copy.deepcopy(hotfix)
        updated_hotfix["active"] = True
        updated_hotfix["sides"]["host"] = None

        pr_title = f"chore(panvk): switch host back to upstream {upstream_tag} (keep guest hotfix)"
        pr_body = (
            f"Automated PanVK hotfix **partial (host-only) switchback** to upstream `{repo}` release **{upstream_tag}**.\n\n"
            f"Upstream `{upstream_tag}` verified the `sync_file` FD leak fix and provides the Android host "
            f"`*-adrenotools.zip`, but does **not** yet ship the Linux glibc `*-EMULATOR.zip` guest archive.\n\n"
            f"### Verification Evidence\n"
            f"{evidence_md}\n\n"
            f"### What This PR Changes\n"
            f"- Clears `drivers/panvk-hotfix.json` `sides.host` (`null`) so Android host switches back to upstream `{upstream_tag}`.\n"
            f"- Keeps `active: true` and `sides.guest` on hotfix `{hotfix_tag}` until upstream restores `*-EMULATOR.zip`.\n"
            f"- Regenerates `drivers/drivers.json` and `store/index.json`.\n\n"
            f"cc @qrzbing\n"
        )
        return {
            **base_result,
            "action": "switchback_host_only",
            "reason": (
                f"Upstream {upstream_tag} verified fixed with host asset, but missing guest EMULATOR.zip; "
                f"ready for host-only switchback."
            ),
            "branch_name": branch_name,
            "pr_title": pr_title,
            "pr_body": pr_body,
            "updated_hotfix": updated_hotfix,
        }

    if guest_overridden and not has_guest_asset:
        action = "upstream_fixed_missing_guest"
        marker = f"<!-- panvk-hotfix-event:{action}:{upstream_tag} -->"
        issue_title = f"[PanVK Hotfix] Upstream {upstream_tag} fixed leak (Android-only), still missing EMULATOR.zip"
        issue_body = (
            f"@qrzbing Upstream `{repo}` release **{upstream_tag}** ({upstream_date or 'date unknown'}) "
            f"verified the `sync_file` FD leak fix, but still lacks a Linux glibc `*-EMULATOR.zip` guest asset.\n\n"
            f"Oronix continues serving the guest hotfix (`{hotfix_tag}`) until upstream ships `*-EMULATOR.zip`.\n\n"
            f"### Verification Evidence\n"
            f"{evidence_md}\n\n"
            f"{marker}\n"
        )
        return {
            **base_result,
            "action": action,
            "reason": (
                f"Upstream {upstream_tag} verified fixed (Android-only), still missing guest EMULATOR.zip."
            ),
            "issue_title": issue_title,
            "issue_body": issue_body,
        }

    return {
        **base_result,
        "action": "noop",
        "reason": (
            f"Upstream {upstream_tag} verified fixed, but required PanVK release assets are not yet present."
        ),
    }


def write_hotfix_atomic(path: Path, hotfix_data: dict[str, Any]) -> None:
    """Validate and atomically write updated panvk-hotfix.json."""
    ud.validate_panvk_hotfix(hotfix_data)
    rendered = json.dumps(hotfix_data, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    tmp_path.replace(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check upstream PanVK releases for sync_file FD leak fix and plan switchback."
    )
    parser.add_argument(
        "--hotfix",
        type=Path,
        default=Path(DEFAULT_HOTFIX_PATH),
        help=f"Path to declarative PanVK hotfix JSON (default: {DEFAULT_HOTFIX_PATH})",
    )
    parser.add_argument(
        "--verify-binary",
        action="store_true",
        help="Download candidate release zip(s) and scan libvulkan_panfrost.so .rodata strings",
    )
    parser.add_argument(
        "--apply-switchback",
        action="store_true",
        help="Write updated_hotfix atomically back to --hotfix when action is switchback_*",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the full JSON evaluation result",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    fetch_json: JsonFetcher | None = None,
    fetch_text: TextFetcher | None = None,
    fetch_bytes: BytesFetcher | None = None,
) -> int:
    args = parse_args(argv)
    if not args.hotfix.is_file():
        print(f"Error: hotfix file not found: {args.hotfix}", file=sys.stderr)
        return 2

    try:
        hotfix = ud.load_panvk_hotfix(args.hotfix)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error loading {args.hotfix}: {exc}", file=sys.stderr)
        return 2

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    if fetch_json is None or fetch_text is None or fetch_bytes is None:
        default_json, default_text, default_bytes = make_http_fetchers(token=token)
        fetch_json = fetch_json or default_json
        fetch_text = fetch_text or default_text
        fetch_bytes = fetch_bytes or default_bytes

    if hotfix.get("active") is not True:
        result = evaluate_switchback(
            hotfix,
            [],
            fetch_json=fetch_json,
            fetch_text=fetch_text,
            fetch_bytes=fetch_bytes,
            verify_binary=args.verify_binary,
        )
    else:
        repo = hotfix["upstreamRepo"]
        releases_url = f"https://api.github.com/repos/{repo}/releases?per_page=30"
        try:
            releases = fetch_json(releases_url)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            print(f"Error fetching releases from {repo}: {exc}", file=sys.stderr)
            return 1
        if not isinstance(releases, list):
            print(f"Error: expected JSON list from {releases_url}", file=sys.stderr)
            return 1
        result = evaluate_switchback(
            hotfix,
            releases,
            fetch_json=fetch_json,
            fetch_text=fetch_text,
            fetch_bytes=fetch_bytes,
            verify_binary=args.verify_binary,
        )

    applied = False
    if args.apply_switchback and result["action"] in ("switchback_full", "switchback_host_only"):
        updated = result.get("updated_hotfix")
        if updated is not None:
            write_hotfix_atomic(args.hotfix, updated)
            applied = True
    result["applied"] = applied

    rendered = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered, encoding="utf-8")
        print(
            f"PanVK upstream check: action={result['action']} "
            f"upstream_tag={result.get('upstream_tag')} "
            f"verified_fixed={result.get('verified_fixed')} "
            f"applied={applied} ({result.get('reason')})"
        )
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
