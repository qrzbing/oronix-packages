"""CLI entry point, 48-column mobile summary, and portal-resilient WebUI launcher."""

from __future__ import annotations

import argparse
import io
import json
import os
import select
import shutil
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

from . import i18n
from .server import _report_to_dict, _resolve_deps, create_server

TERMINAL_WIDTH = 48
MIN_TERMINAL_WIDTH = 28
XDG_OPEN_TIMEOUT_SEC = 3.0
ORONIX_XDG_OPEN = "/run/user/0/bin/xdg-open"

_ANSI_RESET = "\033[0m"
_ANSI_BOLD = "\033[1m"
_ANSI_STATUS = {
    "PASS": "\033[32m",
    "WARN": "\033[33m",
    "FAIL": "\033[31m",
    "SKIP": "\033[90m",
    "INFO": "\033[36m",
}


def char_display_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    return sum(char_display_width(ch) for ch in text)


def wrap_columns(
    text: str,
    width: int = TERMINAL_WIDTH,
    indent: str = "",
    first_indent: str | None = None,
) -> list[str]:
    """Wrap text strictly within `width` display columns (CJK-aware)."""
    cleaned = " ".join(str(text).replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return []
    lead0 = indent if first_indent is None else first_indent
    lines: list[str] = []
    buf: list[str] = []
    cur_indent = lead0
    limit = max(4, width - display_width(cur_indent))
    cur_w = 0
    for ch in cleaned:
        w = char_display_width(ch)
        if cur_w + w > limit and buf:
            lines.append(cur_indent + "".join(buf).rstrip())
            buf = []
            cur_indent = indent
            limit = max(4, width - display_width(cur_indent))
            cur_w = 0
            if ch == " ":
                continue
        buf.append(ch)
        cur_w += w
    if buf:
        lines.append(cur_indent + "".join(buf).rstrip())
    return lines


def detect_terminal_width(
    stream: TextIO,
    env: Mapping[str, str],
    max_width: int = TERMINAL_WIDTH,
) -> int:
    """Return usable terminal column width clamped to [MIN_TERMINAL_WIDTH, max_width]."""
    raw_cols = (env.get("COLUMNS") or "").strip()
    if raw_cols:
        try:
            cols = int(raw_cols)
            if cols > 0:
                return max(MIN_TERMINAL_WIDTH, min(max_width, cols))
        except ValueError:
            pass
    try:
        if stream.isatty():
            cols = os.get_terminal_size(stream.fileno()).columns
            if cols > 0:
                return max(MIN_TERMINAL_WIDTH, min(max_width, cols))
    except (AttributeError, OSError, io.UnsupportedOperation, ValueError):
        pass
    return max_width


def _should_color(stream: TextIO, env: Mapping[str, str]) -> bool:
    if env.get("NO_COLOR"):
        return False
    if (env.get("TERM") or "").lower() == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _colorize(text: str, code: str, enabled: bool) -> str:
    if not enabled or not code:
        return text
    return f"{code}{text}{_ANSI_RESET}"


def _shorten_home(path_str: str, env: Mapping[str, str]) -> str:
    home = env.get("HOME") or ""
    if home and path_str.startswith(home + "/"):
        return "~" + path_str[len(home) :]
    return path_str


def _pick_remediation(item: dict[str, Any], lang: str) -> str:
    if lang == "zh-CN" and item.get("remediation_zh"):
        return str(item["remediation_zh"])
    if lang == "en" and item.get("remediation_en"):
        return str(item["remediation_en"])
    if item.get("remediation_zh") or item.get("remediation_en"):
        return str(item.get("remediation_zh") or item.get("remediation_en"))
    return i18n.get_remediation(str(item.get("remediation_id") or ""), lang)


def render_terminal_summary(
    report: Any,
    *,
    lang: str = i18n.DEFAULT_LANG,
    color: bool = False,
    width: int = TERMINAL_WIDTH,
    artifacts: Mapping[str, str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Render a compact terminal summary guaranteed <= `width` display columns per line."""
    lang = i18n.normalize_lang(lang)
    data = _report_to_dict(report)
    env = env if env is not None else os.environ

    overall = str(data.get("overall") or "PASS")
    code = str(data.get("code") or "OX-000000")
    counts = data.get("counts") or {}
    results = data.get("results") or []

    sep = "=" * width
    dash = "-" * width
    lines: list[str] = [sep]

    # Header: title + [STATUS] + code (wrap if needed to never exceed width)
    header_plain = f"{i18n.t_cli('title', lang)} [{overall}] {code}"
    if display_width(header_plain) <= width:
        badge = _colorize(f"[{overall}]", _ANSI_STATUS.get(overall, "") + _ANSI_BOLD, color)
        lines.append(f"{i18n.t_cli('title', lang)} {badge} {code}")
    else:
        for wl in wrap_columns(header_plain, width=width):
            lines.append(wl)

    count_parts = [
        f"PASS:{counts.get('PASS', 0)}",
        f"WARN:{counts.get('WARN', 0)}",
        f"FAIL:{counts.get('FAIL', 0)}",
    ]
    if counts.get("SKIP", 0):
        count_parts.append(f"SKIP:{counts.get('SKIP', 0)}")
    if counts.get("INFO", 0):
        count_parts.append(f"INFO:{counts.get('INFO', 0)}")
    lines.extend(wrap_columns(" ".join(count_parts), width=width))
    lines.append(dash)

    issues = [r for r in results if r.get("status") in ("FAIL", "WARN")]
    if not issues:
        for wl in wrap_columns(i18n.t_cli("all_pass", lang), width=width):
            lines.append(_colorize(wl, _ANSI_STATUS["PASS"], color))
    else:
        lines.extend(wrap_columns(i18n.t_cli("issues_header", lang), width=width))
        for item in issues:
            st = str(item.get("status") or "WARN")
            pid = str(item.get("id") or "")
            title = i18n.get_probe_title(pid, lang)
            head_plain = f"[{st}] {title}"
            head_wrapped = wrap_columns(head_plain, width=width, indent="  ", first_indent="")
            if head_wrapped:
                tag = f"[{st}]"
                first = head_wrapped[0]
                if first.startswith(tag):
                    first = _colorize(tag, _ANSI_STATUS.get(st, "") + _ANSI_BOLD, color) + first[len(tag) :]
                lines.append(first)
                lines.extend(head_wrapped[1:])
            summary = str(item.get("summary") or "").strip()
            if summary:
                lines.extend(wrap_columns(summary, width=width, indent="  ", first_indent="  "))
            fix = _pick_remediation(item, lang).strip()
            if fix:
                prefix = i18n.t_cli("fix_prefix", lang)
                lines.extend(wrap_columns(f"{prefix}{fix}", width=width, indent="  ", first_indent="  "))

    lines.append(dash)
    if artifacts:
        txt_path = (
            artifacts.get("text_path")
            or artifacts.get("txt")
            or artifacts.get("text")
            or next(
                (v for v in artifacts.values() if isinstance(v, str) and v.endswith(".txt")),
                None,
            )
        )
        if txt_path:
            short = _shorten_home(str(txt_path), env)
            lines.extend(
                wrap_columns(
                    f"{i18n.t_cli('saved_txt', lang)}{short}",
                    width=width,
                    indent="  ",
                    first_indent="",
                )
            )
    lines.extend(wrap_columns(i18n.t_cli("report_hint", lang), width=width))
    lines.append(sep)
    return "\n".join(lines) + "\n"


def _portal_is_failed(report: Any) -> bool:
    data = _report_to_dict(report)
    for item in data.get("results") or []:
        if item.get("id") == "portal.dbus_chooser":
            return item.get("status") == "FAIL"
    return False


def _exit_code_for_report(report: Any) -> int:
    data = _report_to_dict(report)
    if data.get("overall") == "FAIL":
        return 1
    if (data.get("counts") or {}).get("FAIL", 0) > 0:
        return 1
    return 0


def open_browser_uri(url: str, timeout_sec: float = XDG_OPEN_TIMEOUT_SEC) -> bool:
    """Silently try to open URL via Oronix xdg-open bridge with a strict timeout."""
    opener = None
    if os.path.isfile(ORONIX_XDG_OPEN) and os.access(ORONIX_XDG_OPEN, os.X_OK):
        opener = ORONIX_XDG_OPEN
    else:
        opener = shutil.which("xdg-open")
    if not opener:
        return False
    try:
        proc = subprocess.run(
            [opener, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec,
            check=False,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _read_command_line(stdin: TextIO, shutdown_event: threading.Event) -> str | None:
    """Read one line from stdin, waking up promptly if the server shuts down."""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        fd = None

    if fd is None:
        if shutdown_event.is_set():
            return None
        line = stdin.readline()
        return None if line == "" else line

    while not shutdown_event.is_set():
        try:
            ready, _, _ = select.select([fd], [], [], 0.2)
        except (OSError, ValueError):
            return None
        if ready:
            line = stdin.readline()
            return None if line == "" else line
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oronix-doctor", description="Oronix system diagnostics")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cli", action="store_true", help="Print terminal summary and exit")
    mode.add_argument("--json", action="store_true", help="Print JSON report to stdout and exit")
    mode.add_argument("--web", action="store_true", help="Start interactive local WebUI (default)")
    mode.add_argument("--probe-child", metavar="PROBE_ID", help="Internal isolated probe runner")
    parser.add_argument("--profile", default="all", help="Probe profile (default: all)")
    parser.add_argument(
        "--probe",
        action="append",
        dest="probes",
        metavar="PROBE_ID",
        help="Run specific probe ID (repeatable)",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="Start WebUI without invoking xdg-open"
    )
    parser.add_argument(
        "--lang", choices=i18n.SUPPORTED_LANGS, default=None, help="Output language (zh-CN or en)"
    )
    parser.add_argument("--output", metavar="PATH", help="Write report to PATH")
    return parser


def _write_artifacts_safe(engine: Any, report: Any, lang: str) -> dict[str, str | None]:
    write_fn = getattr(engine, "write_doctor_artifacts", None)
    if not callable(write_fn):
        return {}
    try:
        res = write_fn(report, lang=lang)
        return dict(res) if isinstance(res, dict) else {}
    except Exception:
        return {}


def _print_webui_status(
    url: str,
    *,
    opened: bool,
    lang: str,
    stdout: TextIO,
    width: int = TERMINAL_WIDTH,
) -> None:
    keys = ("webui_ready",) if opened else ("fallback_line1", "fallback_line2", "fallback_line3")
    for key in keys:
        for line in wrap_columns(i18n.t_cli(key, lang), width=width):
            stdout.write(line + "\n")
    # URL stands alone on its own unindented line for clean copy-paste on mobile terminals.
    stdout.write(url + "\n")
    stdout.flush()


def main(
    argv: list[str] | None = None,
    *,
    engine_mod: Any = None,
    schema_mod: Any = None,
    open_uri_fn: Callable[[str, float], bool] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    server_factory: Callable[..., Any] | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    inp = stdin if stdin is not None else sys.stdin
    environ = env if env is not None else os.environ

    parser = _build_parser()
    args = parser.parse_args(argv)

    engine, schema = _resolve_deps(engine_mod, schema_mod)

    if args.probe_child:
        result = engine.run_probe_child(args.probe_child)
        out.write(json.dumps(result, ensure_ascii=False) + "\n")
        out.flush()
        return 0

    profiles = getattr(schema, "PROFILES", None) or getattr(engine, "PROFILES")
    all_probe_ids = frozenset(
        getattr(engine, "ALL_PROBE_IDS", None)
        or getattr(schema, "ALL_PROBE_IDS", None)
        or profiles.get("all", ())
    )

    if args.probes:
        bad = [p for p in args.probes if p not in all_probe_ids]
        if bad:
            err.write(f"Unknown probe ID(s): {', '.join(bad)}\n")
            return 2
    elif args.profile not in profiles:
        err.write(f"Unknown profile: {args.profile}\n")
        return 2

    lang = args.lang or i18n.detect_lang(environ)
    color = _should_color(out, environ)
    term_width = detect_terminal_width(out, environ)
    probe_ids = list(dict.fromkeys(args.probes)) if args.probes else None

    report = engine.run_probes(profile=args.profile, probe_ids=probe_ids)

    if args.json:
        payload = json.dumps(_report_to_dict(report), ensure_ascii=False, indent=2) + "\n"
        out.write(payload)
        out.flush()
        if args.output:
            Path(args.output).write_text(payload, encoding="utf-8")
        return _exit_code_for_report(report)

    artifacts = _write_artifacts_safe(engine, report, lang)
    if args.output:
        text_report = engine.format_text_report(report, lang=lang)
        Path(args.output).write_text(text_report, encoding="utf-8")

    out.write(
        render_terminal_summary(
            report, lang=lang, color=color, width=term_width, artifacts=artifacts, env=environ
        )
    )
    out.flush()

    if args.cli:
        return _exit_code_for_report(report)

    factory = server_factory or create_server
    server = factory(
        report,
        engine_mod=engine,
        schema_mod=schema,
        initial_artifacts=artifacts,
        default_lang=lang,
    )
    serve_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
    )
    serve_thread.start()

    try:
        opened = False
        if not args.no_browser and not _portal_is_failed(report):
            opener = open_uri_fn or open_browser_uri
            try:
                opened = bool(opener(server.url, XDG_OPEN_TIMEOUT_SEC))
            except (subprocess.TimeoutExpired, TimeoutError, OSError):
                opened = False

        _print_webui_status(server.url, opened=opened, lang=lang, stdout=out, width=term_width)

        while not server.shutdown_event.is_set():
            out.write(i18n.t_cli("prompt", lang))
            out.flush()
            line = _read_command_line(inp, server.shutdown_event)
            if line is None:
                break
            cmd = line.strip().lower()
            if cmd in ("q", "quit", "exit"):
                break
            if cmd in ("r", "rerun"):
                out.write(i18n.t_cli("rerunning", lang) + "\n")
                out.flush()
                outcome = server.run_and_store(profile=args.profile, probe_ids=probe_ids, lang=lang)
                if outcome is None:
                    out.write(i18n.t_cli("busy", lang) + "\n")
                else:
                    report, artifacts = outcome
                    out.write(
                        render_terminal_summary(
                            report, lang=lang, color=color, width=term_width, artifacts=artifacts, env=environ
                        )
                    )
                out.flush()
    except KeyboardInterrupt:
        out.write("\n")
    finally:
        server.shutdown_event.set()
        server.shutdown()
        server.server_close()
        serve_thread.join(timeout=2.0)
        out.write(i18n.t_cli("bye", lang) + "\n")
        out.flush()

    return _exit_code_for_report(server.get_report())
