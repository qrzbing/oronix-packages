#!/usr/bin/env python3
"""Sync vendored upstream C tools (usb-tools, wm-niri) into oronix-packages.

Pure Python 3 standard library implementation (zero third-party dependencies).
Supports GitHub Releases mode and deterministic offline local-directory mode.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import json
import os
import re
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "oronix-packages-upstream-tools-sync/1.0"

TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
NIX_VERSION_RE = re.compile(r'^([ \t]*version\s*=\s*")([^"]*)(";.*)$', re.MULTILINE)
SYNC_TAG_COMMENT_RE = re.compile(r"^# Upstream synced tag:.*$", re.MULTILINE)

MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per source file
MAX_RELEASES_JSON_BYTES = 4 * 1024 * 1024
ALLOWED_URL_HOSTS = frozenset({"api.github.com", "raw.githubusercontent.com"})

JsonFetcher = Callable[[str], Any]
BytesFetcher = Callable[[str, int], bytes]


@dataclasses.dataclass(frozen=True)
class TargetSpec:
    name: str
    repo: str
    upstream_subdir: str
    dest_rel_dir: str
    default_nix_rel: str
    files: tuple[str, ...]
    update_nix_on_version_only: bool


TARGETS: tuple[TargetSpec, ...] = (
    TargetSpec(
        name="usb-tools",
        repo="Era-Nova/oronix-usbbridge",
        upstream_subdir="cli",
        dest_rel_dir="pkgs/usb-tools/src",
        default_nix_rel="pkgs/usb-tools/default.nix",
        files=(
            "Makefile",
            "jx_vusb_proto.h",
            "oronix-usb.c",
            "oronix-usb-serial.c",
            "oronix-usb-flash.c",
            "test_oronix_usb.c",
            "test_oronix_usb_serial.c",
            "test_oronix_usb_flash.c",
        ),
        update_nix_on_version_only=True,
    ),
    TargetSpec(
        name="wm-niri",
        repo="Era-Nova/oronix",
        upstream_subdir="wm/oronix-wm-niri",
        dest_rel_dir="pkgs/wm-niri",
        default_nix_rel="pkgs/wm-niri/default.nix",
        files=(
            "Makefile",
            "oronix_wm_niri.c",
            "oronix-wm-niri.desktop",
            "oronix-wm-niri.svg",
            "oronix_wm_proto.h",
            "test_niri.c",
        ),
        update_nix_on_version_only=False,
    ),
)

TARGETS_BY_NAME: dict[str, TargetSpec] = {t.name: t for t in TARGETS}


def validate_tag(tag: Any) -> str:
    """Validate strict stable semver release tag (^v[0-9]+\\.[0-9]+\\.[0-9]+$)."""
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid upstream release tag {tag!r}: must match {TAG_RE.pattern}")
    return tag


def parse_semver_tag(tag: str) -> tuple[int, int, int]:
    """Parse a validated vX.Y.Z tag into an integer comparison tuple."""
    validated = validate_tag(tag)
    major, minor, patch = validated[1:].split(".")
    return (int(major), int(minor), int(patch))


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid GitHub repository {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"Invalid GitHub repository {repo!r}")
    return repo


def validate_safe_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise ValueError(f"Unsafe filename: {filename!r}")
    return filename


def validate_safe_rel_subdir(subdir: str) -> tuple[str, ...]:
    if not isinstance(subdir, str) or not subdir or subdir.startswith("/") or "\\" in subdir or "\x00" in subdir:
        raise ValueError(f"Unsafe relative subdir: {subdir!r}")
    parts = subdir.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise ValueError(f"Unsafe relative subdir segment {part!r} in {subdir!r}")
    return tuple(parts)


def validate_https_url(url: str) -> str:
    """Enforce strict HTTPS URL targeting only official GitHub API/raw hosts."""
    if not isinstance(url, str) or not url or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise ValueError(f"Unsafe URL: {url!r}")
    if "\\" in url or "#" in url:
        raise ValueError(f"URL must not contain backslashes or fragments: {url!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"URL must use https:// scheme: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"URL must not contain userinfo: {url!r}")
    if parsed.port is not None:
        raise ValueError(f"URL must not specify a custom port: {url!r}")
    if parsed.netloc.lower() not in ALLOWED_URL_HOSTS or parsed.hostname not in ALLOWED_URL_HOSTS:
        raise ValueError(f"Disallowed URL host {parsed.hostname!r}: {url!r}")
    if parsed.fragment:
        raise ValueError(f"URL must not contain a fragment: {url!r}")
    lower_path = parsed.path.lower()
    if any(tok in lower_path for tok in ("%2e", "%2f", "%5c", "%00")):
        raise ValueError(f"URL path must not contain percent-encoded traversal: {url!r}")
    path_segments = parsed.path.split("/")
    if any(seg in ("..", ".") for seg in path_segments if seg):
        raise ValueError(f"URL path must not contain traversal segments: {url!r}")
    return url


def build_releases_url(repo: str) -> str:
    validated_repo = validate_repo(repo)
    return validate_https_url(f"https://api.github.com/repos/{validated_repo}/releases?per_page=100")


def build_raw_file_url(repo: str, tag: str, subdir: str, filename: str) -> str:
    validated_repo = validate_repo(repo)
    validated_tag = validate_tag(tag)
    subdir_parts = validate_safe_rel_subdir(subdir)
    validated_file = validate_safe_filename(filename)
    rel = "/".join((*subdir_parts, validated_file))
    return validate_https_url(f"https://raw.githubusercontent.com/{validated_repo}/{validated_tag}/{rel}")


def select_latest_stable_tag(releases: Any) -> str:
    """Select the newest non-draft, non-prerelease tag matching ^v[0-9]+\\.[0-9]+\\.[0-9]+$."""
    if not isinstance(releases, list):
        raise ValueError(f"Expected GitHub releases list, got {type(releases).__name__}")

    candidates: list[str] = []
    for item in releases:
        if not isinstance(item, dict):
            continue
        draft = item.get("draft", False)
        prerelease = item.get("prerelease", False)
        if draft is not False or prerelease is not False:
            continue
        tag = item.get("tag_name")
        if isinstance(tag, str) and TAG_RE.fullmatch(tag):
            candidates.append(tag)

    if not candidates:
        raise ValueError(f"No stable non-draft release matching {TAG_RE.pattern} found")
    return max(candidates, key=parse_semver_tag)


class _StrictHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects to non-HTTPS URLs or disallowed hosts, and strip auth off-host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_https_url(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            parsed = urllib.parse.urlsplit(newurl)
            if parsed.hostname != "api.github.com":
                new_req.remove_header("Authorization")
        return new_req


def _read_bounded(stream: Any, max_bytes: int, label: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(65536, max_bytes + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"{label} exceeds {max_bytes} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def make_http_fetchers(token: str | None = None) -> tuple[JsonFetcher, BytesFetcher]:
    """Build strict HTTPS urllib fetchers with bounded reads and 5xx retries."""
    opener = urllib.request.build_opener(_StrictHttpsRedirectHandler())

    def _open_with_retry(url: str, headers: dict[str, str], timeout: int, max_bytes: int) -> bytes:
        validate_https_url(url)
        req = urllib.request.Request(url, headers=headers)
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with opener.open(req, timeout=timeout) as resp:
                    validate_https_url(resp.geturl())
                    return _read_bounded(resp, max_bytes, f"Response from {url}")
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
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token and urllib.parse.urlsplit(url).hostname == "api.github.com":
            headers["Authorization"] = f"Bearer {token}"
        raw = _open_with_retry(url, headers=headers, timeout=30, max_bytes=MAX_RELEASES_JSON_BYTES)
        return json.loads(raw.decode("utf-8"))

    def fetch_bytes(url: str, max_bytes: int = MAX_FILE_BYTES) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        return _open_with_retry(url, headers=headers, timeout=60, max_bytes=max_bytes)

    return fetch_json, fetch_bytes


def _read_regular_file_nofollow(path: Path, max_bytes: int) -> bytes:
    """Read a regular non-symlink file with O_NOFOLLOW and strict size cap."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing symlink file: {path}") from exc
        if exc.errno == errno.ENOENT:
            raise FileNotFoundError(f"Missing required file: {path}") from exc
        raise ValueError(f"Unable to open file {path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular file: {path}")
        if st.st_size > max_bytes:
            raise ValueError(f"File {path} is {st.st_size} bytes (exceeds {max_bytes} byte limit)")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return _read_bounded(fh, max_bytes, f"File {path}")
    finally:
        if fd >= 0:
            os.close(fd)


def _walk_real_dir(root: Path, rel_parts: tuple[str, ...]) -> Path:
    """Walk relative directory segments under root, rejecting symlinks and non-dirs."""
    cur = root
    for part in rel_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Missing required directory: {cur}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink directory: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Expected directory, found non-directory: {cur}")
    return cur


def read_local_source_file(
    base_dir: Path,
    subdir: str,
    filename: str,
    *,
    allowlist: tuple[str, ...],
    max_bytes: int = MAX_FILE_BYTES,
) -> bytes:
    """Safely read one allowlisted upstream file from a local checkout."""
    validated_file = validate_safe_filename(filename)
    if validated_file not in allowlist:
        raise ValueError(f"File {validated_file!r} is not in allowlist")
    subdir_parts = validate_safe_rel_subdir(subdir)

    try:
        base_st = os.lstat(base_dir)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Local upstream directory does not exist: {base_dir}") from exc
    if stat.S_ISLNK(base_st.st_mode):
        raise ValueError(f"Refusing symlink upstream root directory: {base_dir}")
    if not stat.S_ISDIR(base_st.st_mode):
        raise ValueError(f"Local upstream path is not a directory: {base_dir}")

    base_resolved = base_dir.resolve(strict=True)
    parent_dir = _walk_real_dir(base_dir, subdir_parts)
    file_path = parent_dir / validated_file

    data = _read_regular_file_nofollow(file_path, max_bytes=max_bytes)
    try:
        file_path.resolve(strict=True).relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"Path traversal detected for {file_path}") from exc
    return data


def _read_existing_vendored_file(dest_dir: Path, filename: str) -> bytes | None:
    """Read an existing vendored destination file, rejecting symlinks/non-regular files."""
    validated_file = validate_safe_filename(filename)
    path = dest_dir / validated_file
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink destination file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing non-regular destination file: {path}")
    return _read_regular_file_nofollow(path, max_bytes=MAX_FILE_BYTES)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomically write bytes to path without following a destination symlink."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing to overwrite symlink: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing to overwrite non-regular file: {path}")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.tmp.", delete=False) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def extract_nix_version(nix_text: str) -> str:
    """Extract the unique `version = "...";` value from a package default.nix."""
    matches = list(NIX_VERSION_RE.finditer(nix_text))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly 1 version assignment in default.nix, found {len(matches)}")
    return matches[0].group(2)


def update_default_nix_text(
    nix_text: str,
    *,
    repo: str,
    subdir: str,
    tag: str,
) -> str:
    """Update version and upstream synced tag header comment in default.nix."""
    validated_tag = validate_tag(tag)
    validated_repo = validate_repo(repo)
    subdir_clean = "/".join(validate_safe_rel_subdir(subdir))
    version_str = validated_tag[1:]

    # Validate there is exactly one version assignment before mutating.
    extract_nix_version(nix_text)
    updated = NIX_VERSION_RE.sub(
        lambda m: f"{m.group(1)}{version_str}{m.group(3)}",
        nix_text,
        count=1,
    )

    tree_url_re = re.compile(
        rf"^(#\s+https://github\.com/{re.escape(validated_repo)}/tree/)([^/\s]+)(/{re.escape(subdir_clean)}\s*)$",
        re.MULTILINE,
    )
    updated = tree_url_re.sub(
        lambda m: f"{m.group(1)}{validated_tag}{m.group(3)}",
        updated,
        count=1,
    )

    sync_comment = f"# Upstream synced tag: {validated_repo}@{validated_tag} ({subdir_clean}/)"
    if SYNC_TAG_COMMENT_RE.search(updated):
        updated = SYNC_TAG_COMMENT_RE.sub(lambda _: sync_comment, updated, count=1)
    else:
        tree_match = tree_url_re.search(updated)
        if tree_match:
            insert_pos = tree_match.end()
            updated = updated[:insert_pos] + "\n" + sync_comment + updated[insert_pos:]
        else:
            updated = sync_comment + "\n" + updated

    return updated


def _format_target_pr(spec: TargetSpec, tag: str, changed_files: list[str]) -> tuple[str, str]:
    if not changed_files:
        return "", ""
    pr_title = f"chore({spec.name}): sync upstream {spec.repo}@{tag}"
    release_url = f"https://github.com/{spec.repo}/releases/tag/{tag}"
    lines = [
        f"### `{spec.name}` ({spec.repo} [`{tag}`]({release_url}))",
        f"- Upstream directory: `{spec.upstream_subdir}/`",
        f"- Changed files ({len(changed_files)}):",
    ]
    for rel in changed_files:
        lines.append(f"  - `{rel}`")
    return pr_title, "\n".join(lines)


def _format_combined_pr(target_results: dict[str, dict[str, Any]]) -> tuple[str, str]:
    changed_targets = [
        (name, info)
        for name, info in target_results.items()
        if info.get("changed")
    ]
    if not changed_targets:
        return "", ""

    summary_parts = [f"{name} {info['tag']}" for name, info in changed_targets]
    pr_title = f"chore(pkgs): sync upstream C tools ({', '.join(summary_parts)})"

    body_lines = [
        "Automated upstream C-tool drift-guard sync generated by `scripts/sync_upstream_tools.py`.",
        "",
    ]
    for _, info in changed_targets:
        body_lines.append(info["pr_body"])
        body_lines.append("")
    body_lines.extend(
        [
            "### Verification",
            "- `PYTHONPATH=pkgs/doctor/src python3 -m unittest discover -s tests -v`",
            "- `python3 scripts/check_catalog_flake.py`",
            "- `python3 scripts/generate_store_index.py --check`",
            "- `nix flake check`",
            "",
        ]
    )
    return pr_title, "\n".join(body_lines)


def sync_target(
    spec: TargetSpec,
    *,
    repo_root: Path,
    local_dir: Path | None = None,
    explicit_tag: str | None = None,
    check_only: bool = False,
    fetch_json: JsonFetcher | None = None,
    fetch_bytes: BytesFetcher | None = None,
) -> dict[str, Any]:
    """Sync one vendored C-tool target and return its structured report dict."""
    if local_dir is not None and not explicit_tag:
        raise ValueError(f"Explicit tag is required in local mode for {spec.name}")

    if explicit_tag is not None:
        tag = validate_tag(explicit_tag)
    else:
        if fetch_json is None:
            raise ValueError("fetch_json is required when resolving releases from GitHub")
        releases_url = build_releases_url(spec.repo)
        tag = select_latest_stable_tag(fetch_json(releases_url))

    dest_rel_parts = validate_safe_rel_subdir(spec.dest_rel_dir)
    dest_dir = _walk_real_dir(repo_root, dest_rel_parts)

    nix_rel_parts = validate_safe_rel_subdir(spec.default_nix_rel)
    nix_parent = _walk_real_dir(repo_root, nix_rel_parts[:-1])
    nix_path = nix_parent / nix_rel_parts[-1]
    existing_nix_bytes = _read_regular_file_nofollow(nix_path, max_bytes=MAX_FILE_BYTES)
    existing_nix_text = existing_nix_bytes.decode("utf-8")
    current_version = extract_nix_version(existing_nix_text)

    fetched: dict[str, bytes] = {}
    for filename in spec.files:
        if local_dir is not None:
            content = read_local_source_file(
                local_dir,
                spec.upstream_subdir,
                filename,
                allowlist=spec.files,
                max_bytes=MAX_FILE_BYTES,
            )
        else:
            if fetch_bytes is None:
                raise ValueError("fetch_bytes is required when downloading files from GitHub")
            raw_url = build_raw_file_url(spec.repo, tag, spec.upstream_subdir, filename)
            content = fetch_bytes(raw_url, MAX_FILE_BYTES)
            if not isinstance(content, (bytes, bytearray)):
                raise ValueError(f"Expected bytes from {raw_url}, got {type(content).__name__}")
            content = bytes(content)
            if len(content) > MAX_FILE_BYTES:
                raise ValueError(f"Downloaded file {filename} exceeds {MAX_FILE_BYTES} byte limit")
        fetched[filename] = content

    changed_src_files: list[str] = []
    pending_writes: list[tuple[Path, bytes]] = []
    for filename in spec.files:
        existing_bytes = _read_existing_vendored_file(dest_dir, filename)
        new_bytes = fetched[filename]
        if existing_bytes != new_bytes:
            rel_path = f"{spec.dest_rel_dir}/{filename}"
            changed_src_files.append(rel_path)
            pending_writes.append((dest_dir / filename, new_bytes))

    tag_no_v = tag[1:]
    should_update_nix = bool(changed_src_files) or (
        spec.update_nix_on_version_only and current_version != tag_no_v
    )

    changed_files = list(changed_src_files)
    if should_update_nix:
        updated_nix_text = update_default_nix_text(
            existing_nix_text,
            repo=spec.repo,
            subdir=spec.upstream_subdir,
            tag=tag,
        )
        updated_nix_bytes = updated_nix_text.encode("utf-8")
        if updated_nix_bytes != existing_nix_bytes:
            changed_files.append(spec.default_nix_rel)
            pending_writes.append((nix_path, updated_nix_bytes))

    if not check_only:
        for path, data in pending_writes:
            _atomic_write_bytes(path, data, mode=0o644)

    changed = bool(changed_files)
    pr_title, pr_body = _format_target_pr(spec, tag, changed_files)
    return {
        "changed": changed,
        "repo": spec.repo,
        "tag": tag,
        "changed_files": changed_files,
        "pr_title": pr_title,
        "pr_body": pr_body,
    }


def sync_upstream_tools(
    *,
    repo_root: Path = REPO_ROOT,
    usbbridge_dir: Path | None = None,
    usbbridge_tag: str | None = None,
    oronix_dir: Path | None = None,
    oronix_tag: str | None = None,
    check_only: bool = False,
    github_token: str | None = None,
    fetch_json: JsonFetcher | None = None,
    fetch_bytes: BytesFetcher | None = None,
) -> dict[str, Any]:
    """Run upstream C-tool sync for all configured targets."""
    if usbbridge_dir is not None and not usbbridge_tag:
        raise ValueError("--usbbridge-tag is required when --usbbridge-dir is specified")
    if oronix_dir is not None and not oronix_tag:
        raise ValueError("--oronix-tag is required when --oronix-dir is specified")

    needs_http = (usbbridge_dir is None) or (oronix_dir is None)
    if needs_http and (fetch_json is None or fetch_bytes is None):
        http_json, http_bytes = make_http_fetchers(token=github_token)
        if fetch_json is None:
            fetch_json = http_json
        if fetch_bytes is None:
            fetch_bytes = http_bytes

    local_cfg: dict[str, tuple[Path | None, str | None]] = {
        "usb-tools": (usbbridge_dir, usbbridge_tag),
        "wm-niri": (oronix_dir, oronix_tag),
    }

    target_reports: dict[str, dict[str, Any]] = {}
    for spec in TARGETS:
        local_dir, explicit_tag = local_cfg[spec.name]
        target_reports[spec.name] = sync_target(
            spec,
            repo_root=repo_root,
            local_dir=local_dir,
            explicit_tag=explicit_tag,
            check_only=check_only,
            fetch_json=fetch_json,
            fetch_bytes=fetch_bytes,
        )

    overall_changed = any(t["changed"] for t in target_reports.values())
    all_changed_files = [
        rel
        for t in target_reports.values()
        for rel in t["changed_files"]
    ]
    pr_title, pr_body = _format_combined_pr(target_reports)

    return {
        "changed": overall_changed,
        "check_only": check_only,
        "changed_files": all_changed_files,
        "pr_title": pr_title,
        "pr_body": pr_body,
        "targets": target_reports,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync vendored upstream C tools (usb-tools, wm-niri) from GitHub releases or local checkouts."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help=f"Path to oronix-packages repository root (default: {REPO_ROOT})",
    )
    parser.add_argument(
        "--usbbridge-dir",
        type=Path,
        default=None,
        help="Local Era-Nova/oronix-usbbridge checkout directory (offline mode for usb-tools)",
    )
    parser.add_argument(
        "--usbbridge-tag",
        type=str,
        default=None,
        help="Explicit upstream tag (vX.Y.Z) for usb-tools (required with --usbbridge-dir)",
    )
    parser.add_argument(
        "--oronix-dir",
        type=Path,
        default=None,
        help="Local Era-Nova/oronix checkout directory (offline mode for wm-niri)",
    )
    parser.add_argument(
        "--oronix-tag",
        type=str,
        default=None,
        help="Explicit upstream tag (vX.Y.Z) for wm-niri (required with --oronix-dir)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Dry-run mode: compute diff and report without modifying any repository files.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Write structured JSON sync report to this file path.",
    )
    parser.add_argument(
        "--github-token",
        type=str,
        default=None,
        help="Optional GitHub API token (defaults to GITHUB_TOKEN env var).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = args.github_token if args.github_token is not None else os.environ.get("GITHUB_TOKEN")

    try:
        report = sync_upstream_tools(
            repo_root=args.repo_root,
            usbbridge_dir=args.usbbridge_dir,
            usbbridge_tag=args.usbbridge_tag,
            oronix_dir=args.oronix_dir,
            oronix_tag=args.oronix_tag,
            check_only=args.check,
            github_token=token or None,
        )
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    mode = "check" if args.check else "sync"
    for name, info in report["targets"].items():
        if info["changed"]:
            print(
                f"[{mode}] {name} ({info['repo']}@{info['tag']}): "
                f"{len(info['changed_files'])} file(s) changed: {', '.join(info['changed_files'])}"
            )
        else:
            print(f"[{mode}] {name} ({info['repo']}@{info['tag']}): up to date")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
