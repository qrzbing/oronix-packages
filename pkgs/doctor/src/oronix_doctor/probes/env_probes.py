"""Fonts, Nix binary cache, loopback, and sandbox environment probe (#14)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..redact import redact_text
from ..schema import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_WARN,
    ProbeResult,
)

_MAX_CACHE_INFO_BYTES = 4096
_BAD_CALIBRI_TOKENS = ("carroisgothicsc", "carrois gothic sc", "androidclock", "clockopia")
_SANDBOX_ENV_KEYS: tuple[str, ...] = (
    "ELECTRON_DISABLE_SANDBOX",
    "MOZ_SHM_NO_SEALS",
    "GLYCIN_DISABLE_SANDBOX",
    "QTWEBENGINE_DISABLE_SANDBOX",
    "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS",
    "ORONIX_NO_SANDBOX",
    "MOZ_DISABLE_CONTENT_SANDBOX",
)


def parse_nix_substituters(nix_conf_path: str) -> list[str]:
    """Extract HTTP(S) substituter URLs from nix.conf (substituters / extra-substituters)."""
    urls: list[str] = []
    seen: set[str] = set()
    if not os.path.isfile(nix_conf_path):
        return urls
    try:
        with open(nix_conf_path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(65536)
    except OSError:
        return urls

    for line in raw.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        sep = "+=" if "+=" in line else ("=" if "=" in line else "")
        if not sep:
            continue
        key, val = line.split(sep, 1)
        key = key.strip()
        if key not in ("substituters", "extra-substituters"):
            continue
        for tok in val.split():
            if tok.startswith(("http://", "https://")) and tok not in seen:
                seen.add(tok)
                urls.append(tok)
    return urls


def _check_nix_cache_url(url: str, timeout_sec: float) -> dict[str, Any]:
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))
    target = base + "/nix-cache-info"
    safe_url = redact_text(base, single_line=True)
    req = urllib.request.Request(target, headers={"User-Agent": "oronix-doctor/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read(_MAX_CACHE_INFO_BYTES).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(_MAX_CACHE_INFO_BYTES).decode("utf-8", errors="replace")
        except Exception:
            pass
        return {"url": safe_url, "status": "http_error", "http_code": exc.code, "hijacked": False, "detail": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"url": safe_url, "status": "unreachable", "hijacked": False, "detail": str(exc)[:120]}

    if "StoreDir: /nix/store" in body:
        return {"url": safe_url, "status": "ok", "http_code": status, "hijacked": False}

    low = body.lower()
    is_html = "<html" in low or "<!doctype" in low or "<title" in low
    return {
        "url": safe_url,
        "status": "hijacked" if is_html else "invalid",
        "http_code": status,
        "hijacked": True,
        "detail": "HTML captive portal/hijack" if is_html else "missing StoreDir: /nix/store",
    }


def _check_fc_match(pattern: str, timeout_sec: float = 2.0) -> str:
    exe = shutil.which("fc-match")
    if not exe:
        return ""
    try:
        proc = subprocess.run(
            [exe, "--format=%{family}|%{file}", pattern],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _check_loopback(timeout_sec: float = 1.0) -> tuple[bool, str]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli: socket.socket | None = None
    conn: socket.socket | None = None
    try:
        srv.settimeout(timeout_sec)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.create_connection(("127.0.0.1", port), timeout=timeout_sec)
        cli.settimeout(timeout_sec)
        conn, _ = srv.accept()
        conn.settimeout(timeout_sec)
        cli.sendall(b"ok")
        got = conn.recv(2)
        return (got == b"ok"), f"127.0.0.1:{port}"
    except OSError as exc:
        return False, str(exc)
    finally:
        for s in (conn, cli, srv):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def probe_env_fonts_nix_sandbox(
    *,
    nix_conf_path: str = "/etc/nix/nix.conf",
    http_timeout_sec: float = 2.0,
    check_fonts: bool = True,
) -> ProbeResult:
    """#14 Check Chinese/Calibri font matching, Nix cache info (captive portal hijack), loopback, and sandbox env."""
    t0 = time.monotonic()
    metrics: dict[str, Any] = {}
    warnings: list[str] = []
    failures: list[str] = []
    rem_id = "ok"
    rem_en = ""
    rem_zh = ""

    # 1. Fonts via fc-match
    fc_avail = bool(shutil.which("fc-match")) if check_fonts else False
    metrics["fc_match_available"] = fc_avail
    if fc_avail:
        zh_match = _check_fc_match(":lang=zh-cn")
        calibri_match = _check_fc_match("Calibri")
        metrics["font_zh_cn"] = zh_match
        metrics["font_calibri"] = calibri_match
        if not zh_match:
            warnings.append("fc-match :lang=zh-cn returned empty")
        if any(tok in calibri_match.lower() for tok in _BAD_CALIBRI_TOKENS):
            warnings.append(f"Calibri resolved to specialty/small-caps font ({calibri_match})")
            rem_id = "font_calibri_carrois"
            rem_en = "Calibri matched CarroisGothicSC/Clock font; ensure Oronix fonts.conf is active."
            rem_zh = "Calibri 误匹配为 CarroisGothicSC 等特殊字体，请检查 Oronix 字体配置是否生效。"

    # 2. Nix substituter /nix-cache-info check (<= 4 KiB read, 2s timeout per cache, bounded total wall time)
    cache_urls = parse_nix_substituters(nix_conf_path)[:4]
    cache_results: list[dict[str, Any]] = []
    cache_t0 = time.monotonic()
    for url in cache_urls:
        if cache_results and (time.monotonic() - cache_t0) >= 3.5:
            break
        cache_results.append(_check_nix_cache_url(url, http_timeout_sec))
    metrics["nix_caches"] = cache_results

    hijacked = [c for c in cache_results if c.get("hijacked")]
    unreachable = [c for c in cache_results if c.get("status") in ("unreachable", "http_error")]
    if hijacked:
        failures.append(f"Nix cache hijacked/invalid: {hijacked[0]['url']} ({hijacked[0].get('detail', '')})")
        rem_id = "nix_cache_hijacked"
        rem_en = "Nix binary cache returned non-cache content (possible captive portal / campus Wi-Fi hijack); authenticate Wi-Fi or switch mirror."
        rem_zh = "Nix 二进制缓存返回了异常/HTML 页面（疑似校园网认证劫持或代理拦截），请先完成网络认证或切换镜像源。"
    elif cache_results and len(unreachable) == len(cache_results):
        warnings.append(f"All {len(cache_results)} Nix binary cache(s) unreachable")
        if rem_id == "ok":
            rem_id = "nix_cache_unreachable"
            rem_en = "Cannot reach configured Nix binary caches; check network/proxy or switch mirror preset in Oronix Settings."
            rem_zh = "无法访问已配置的 Nix 二进制缓存，请检查网络连接/代理或在 Oronix 设置中切换镜像源。"

    # 3. 127.0.0.1 loopback check
    lo_ok, lo_info = _check_loopback()
    metrics["loopback_ok"] = lo_ok
    if not lo_ok:
        failures.append(f"127.0.0.1 loopback failed: {lo_info}")
        rem_id = "loopback_failed"
        rem_en = "Local 127.0.0.1 TCP loopback failed; local services (PulseAudio/WebUI/dev servers) cannot bind."
        rem_zh = "本地 127.0.0.1 TCP 回环自检失败，音频桥接与本地服务将无法工作。"

    # 4. Sandbox & dangerous environment variables
    sandbox_vars: dict[str, str] = {}
    for key in _SANDBOX_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            sandbox_vars[key] = redact_text(val, single_line=True)[:32]
    metrics["sandbox_vars"] = sandbox_vars

    moz_no_seals = os.environ.get("MOZ_SHM_NO_SEALS")
    if moz_no_seals is not None and moz_no_seals.strip() not in ("", "0"):
        warnings.append("MOZ_SHM_NO_SEALS is set")
        if rem_id == "ok":
            rem_id = "moz_shm_no_seals_conflict"
            rem_en = "Remove MOZ_SHM_NO_SEALS=1; it disables Firefox memfd sealing."
            rem_zh = "请移除危险环境变量 MOZ_SHM_NO_SEALS=1，避免破坏 Firefox memfd 封存机制。"

    ms = int((time.monotonic() - t0) * 1000)
    detail_parts = [
        f"loopback={'ok' if lo_ok else 'fail'}",
        f"caches={sum(1 for c in cache_results if c['status'] == 'ok')}/{len(cache_results)}",
        f"sandbox_vars={','.join(sorted(sandbox_vars)) or 'none'}",
    ]
    if fc_avail:
        detail_parts.append(f"zh={metrics.get('font_zh_cn', '')[:48]}")
        detail_parts.append(f"calibri={metrics.get('font_calibri', '')[:48]}")
    detail = "; ".join(detail_parts)

    if failures:
        return ProbeResult(
            id="env.fonts_nix_sandbox",
            subsystem="env",
            status=STATUS_FAIL,
            duration_ms=ms,
            summary="; ".join(failures),
            detail=detail,
            remediation_id=rem_id,
            remediation_en=rem_en,
            remediation_zh=rem_zh,
            metrics=metrics,
        )

    if warnings:
        return ProbeResult(
            id="env.fonts_nix_sandbox",
            subsystem="env",
            status=STATUS_WARN,
            duration_ms=ms,
            summary="; ".join(warnings),
            detail=detail,
            remediation_id=rem_id if rem_id != "ok" else "env_warning",
            remediation_en=rem_en or "Review font, Nix cache, or sandbox environment warnings.",
            remediation_zh=rem_zh or "请根据提示核查字体、Nix 镜像缓存或沙盒环境变量设置。",
            metrics=metrics,
        )

    return ProbeResult(
        id="env.fonts_nix_sandbox",
        subsystem="env",
        status=STATUS_PASS,
        duration_ms=ms,
        summary=f"Environment ok (loopback=ok, caches={len(cache_results)}, fonts={'ok' if fc_avail else 'n/a'})",
        detail=detail,
        remediation_id="ok",
        metrics=metrics,
    )
