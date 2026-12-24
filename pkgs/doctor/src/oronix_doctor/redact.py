"""Privacy redaction and control-character sanitization aligned with Oronix DiagnosticsLogic."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "<redacted>"

# ANSI OSC (ESC ] ... BEL/ST), CSI (ESC [ ... final), and 2-byte ESC sequences.
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f]")

_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL credentials: scheme://user:pass@host -> scheme://<redacted>@host
    (re.compile(r"(?i)([a-z][a-z0-9+.-]{1,15}://)([^\s/@\"'<>]+)@"), rf"\1{REDACTED}@"),
    # Proxy env assignments (http_proxy/https_proxy/all_proxy/ftp_proxy)
    (
        re.compile(
            r"(?i)(\b(?:http|https|all|ftp)_proxy\s*=\s*)"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s;,\r\n\"')\]}]+)"
        ),
        rf"\1{REDACTED}",
    ),
    # HTTP authorization & cookie headers
    (
        re.compile(
            r"(?i)((?:^|[\r\n\s(\[;,])"
            r"(?:proxy-authorization|authorization|set-cookie|cookie|x-auth-token|x-api-key|x-access-token)"
            r"\s*:\s*)([^\r\n]+)"
        ),
        rf"\1{REDACTED}",
    ),
    # Bearer / Basic tokens
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    # Key=value or Key: value secrets
    (
        re.compile(
            r"(?i)(\b(?:access_token|refresh_token|auth_token|api_key|apikey|"
            r"client_secret|private_key|token|password|passwd|secret)\s*[=:]\s*)"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s&,;\r\n\"')\]}]+)"
        ),
        rf"\1{REDACTED}",
    ),
    # PulseAudio cookie assignments or hex values
    (
        re.compile(
            r"(?i)(\bpulse[-_]cookie\s*[=:]\s*)"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s&,;\r\n\"')\]}]+)"
        ),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(
            r"(?i)((?:^|[\s(\[])pulse[-_]cookie(?:\s*:\s*|\s+))"
            r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[0-9a-fA-F]{16,})"
        ),
        rf"\1{REDACTED}",
    ),
    # Personal Linux home & Android external storage paths (keeps /nix/store, /etc, /proc, today.honkai.oronix)
    (re.compile(r"(/home/)([^/\s\"'<>:,;)\]]+)"), rf"\1{REDACTED}"),
    (re.compile(r"(/storage/emulated/\d+/)([^\s\"'<>:,;)\]]+)"), rf"\1{REDACTED}"),
    (re.compile(r"(/storage/[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}/)([^\s\"'<>:,;)\]]+)"), rf"\1{REDACTED}"),
    (re.compile(r"((?:/mnt)?/sdcard/)([^\s\"'<>:,;)\]]+)"), rf"\1{REDACTED}"),
    (re.compile(r"(/data/media/\d+/)([^\s\"'<>:,;)\]]+)"), rf"\1{REDACTED}"),
)


def strip_control_chars(text: str, *, single_line: bool = False) -> str:
    """Remove ANSI escape sequences and non-printable control characters."""
    if not text:
        return ""
    out = _ANSI_OSC_RE.sub("", text)
    out = _ANSI_CSI_RE.sub("", out)
    out = _ANSI_ESC_RE.sub("", out)
    out = out.replace("\r\n", "\n").replace("\r", "")
    if single_line:
        out = out.replace("\n", " ").replace("\t", " ")
        out = _CTRL_SINGLE_RE.sub("", out)
        return " ".join(out.split())
    return _CTRL_MULTI_RE.sub("", out)


def redact_text(text: str, *, single_line: bool = False) -> str:
    """Strip ANSI/control characters and redact credentials, tokens, cookies, and personal paths."""
    if not text:
        return ""
    out = strip_control_chars(text, single_line=False)
    for pattern, repl in _REDACTION_RULES:
        out = pattern.sub(repl, out)
    if single_line:
        out = out.replace("\n", " ").replace("\t", " ")
        out = _CTRL_SINGLE_RE.sub("", out)
        return " ".join(out.split())
    return out


def redact_value(value: Any) -> Any:
    """Recursively redact strings inside JSON-like containers."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    return value
