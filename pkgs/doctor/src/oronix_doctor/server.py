"""Hardened 127.0.0.1:0 local WebUI server for oronix-doctor."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import i18n

MAX_POST_BYTES = 8192

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'self' 'unsafe-inline'; connect-src 'self'; "
        "img-src 'self' data:; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'; object-src 'none'",
    ),
)

_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_UI_HTML_PATH = Path(__file__).resolve().with_name("ui.html")


def _report_to_dict(report: Any) -> dict[str, Any]:
    if hasattr(report, "to_dict"):
        return dict(report.to_dict())
    if isinstance(report, dict):
        return dict(report)
    raise TypeError(f"Unsupported report type: {type(report).__name__}")


def _resolve_deps(engine_mod: Any = None, schema_mod: Any = None) -> tuple[Any, Any]:
    """Resolve runtime engine/schema modules while supporting test DI without D1A."""
    if engine_mod is None:
        from . import engine as engine_mod  # type: ignore[import-not-found]
    if schema_mod is None:
        if hasattr(engine_mod, "PROFILES") and hasattr(engine_mod, "LAB_TESTS"):
            schema_mod = engine_mod
        else:
            from . import schema as schema_mod  # type: ignore[import-not-found]
    return engine_mod, schema_mod


def _serialize_profiles(profiles: dict[str, Any]) -> dict[str, list[str]]:
    return {str(name): [str(pid) for pid in pids] for name, pids in profiles.items()}


def _serialize_lab_tests(lab_tests: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for lab_id, meta in lab_tests.items():
        lid = str(lab_id)
        info = i18n.LAB_INFO.get(lid, {})
        meta_dict = meta if isinstance(meta, dict) else {}
        timeout = meta_dict.get("timeout_sec")
        items.append(
            {
                "id": lid,
                "title_zh": info.get("title_zh") or str(meta_dict.get("title_zh") or lid),
                "title_en": info.get("title_en") or str(meta_dict.get("title_en") or lid),
                "desc_zh": info.get("desc_zh") or str(meta_dict.get("desc_zh") or ""),
                "desc_en": info.get("desc_en") or str(meta_dict.get("desc_en") or ""),
                "timeout_sec": timeout if isinstance(timeout, (int, float)) else None,
            }
        )
    return items


class DoctorServer(ThreadingHTTPServer):
    """Loopback-only HTTP server with 128-bit Bearer auth and single-flight execution."""

    allow_reuse_address = False
    daemon_threads = True

    def __init__(
        self,
        initial_report: Any,
        *,
        engine_mod: Any = None,
        schema_mod: Any = None,
        token: str | None = None,
        ui_html_path: Path | None = None,
        initial_artifacts: dict[str, str | None] | None = None,
        default_lang: str = i18n.DEFAULT_LANG,
    ) -> None:
        self.engine, self.schema = _resolve_deps(engine_mod, schema_mod)
        self.profiles: dict[str, tuple[str, ...]] = dict(
            getattr(self.schema, "PROFILES", None) or getattr(self.engine, "PROFILES")
        )
        self.lab_tests: dict[str, Any] = dict(
            getattr(self.schema, "LAB_TESTS", None) or getattr(self.engine, "LAB_TESTS")
        )
        all_ids = getattr(self.engine, "ALL_PROBE_IDS", None) or getattr(
            self.schema, "ALL_PROBE_IDS", None
        )
        if all_ids is None:
            all_ids = self.profiles.get("all", ())
        self.all_probe_ids: frozenset[str] = frozenset(str(pid) for pid in all_ids)

        self.token: str = token if token is not None else secrets.token_hex(16)
        self.default_lang: str = i18n.normalize_lang(default_lang)
        self.ui_html_bytes: bytes = (ui_html_path or _UI_HTML_PATH).read_bytes()

        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._report: Any = initial_report
        self._artifacts: dict[str, str | None] = dict(initial_artifacts or {})
        self.shutdown_event = threading.Event()

        super().__init__(("127.0.0.1", 0), _DoctorRequestHandler)
        self.port: int = int(self.server_address[1])
        self.allowed_hosts: frozenset[str] = frozenset(
            (f"127.0.0.1:{self.port}", f"localhost:{self.port}")
        )
        self.allowed_origins: frozenset[str] = frozenset(
            (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}")
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#token={self.token}"

    @property
    def is_running(self) -> bool:
        return self._run_lock.locked()

    def get_report(self) -> Any:
        with self._state_lock:
            return self._report

    def get_artifacts(self) -> dict[str, str | None]:
        with self._state_lock:
            return dict(self._artifacts)

    def update_report(
        self, report: Any, artifacts: dict[str, str | None] | None = None
    ) -> None:
        with self._state_lock:
            self._report = report
            if artifacts is not None:
                self._artifacts = dict(artifacts)

    def run_and_store(
        self,
        *,
        profile: str = "all",
        probe_ids: list[str] | None = None,
        lang: str | None = None,
    ) -> tuple[Any, dict[str, str | None]] | None:
        """Execute probes under the single-flight lock; returns None if already busy."""
        if not self._run_lock.acquire(blocking=False):
            return None
        try:
            report = self.engine.run_probes(profile=profile, probe_ids=probe_ids)
            artifacts: dict[str, str | None] = {}
            write_fn = getattr(self.engine, "write_doctor_artifacts", None)
            if callable(write_fn):
                try:
                    written = write_fn(report, lang=i18n.normalize_lang(lang or self.default_lang))
                    if isinstance(written, dict):
                        artifacts = dict(written)
                except Exception:
                    artifacts = {}
            self.update_report(report, artifacts)
            return report, artifacts
        finally:
            self._run_lock.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _DoctorRequestHandler(BaseHTTPRequestHandler):
    server: DoctorServer
    server_version = "oronix-doctor"
    sys_version = ""
    timeout = 5.0

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        self._send_json(code, {"ok": False, "error": (message or "error").lower().replace(" ", "_")})

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for name, value in extra_headers:
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _check_host(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip() not in self.server.allowed_hosts:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden_host"})
            return False
        return True

    def _check_origin(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        if len(origins) > 1:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden_origin"})
            return False
        if len(origins) == 1:
            origin = origins[0].strip()
            if origin == "null" or origin not in self.server.allowed_origins:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden_origin"})
                return False
        return True

    def _check_auth(self, query_params: dict[str, list[str]]) -> bool:
        # Explicitly reject any ?token= query parameter to prevent URL token leakage.
        if "token" in query_params:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False
        auth_headers = self.headers.get_all("Authorization") or []
        if len(auth_headers) != 1:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False
        auth = auth_headers[0]
        if not auth.startswith("Bearer "):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False
        provided = auth[len("Bearer ") :]
        if not hmac.compare_digest(provided.encode("utf-8"), self.server.token.encode("utf-8")):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _read_json_body(self, *, allow_empty: bool = False) -> dict[str, Any] | None:
        if self.headers.get_all("Transfer-Encoding"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "chunked_not_allowed"})
            return None

        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"})
            return None
        length = 0
        if len(cl_headers) == 1:
            try:
                length = int(cl_headers[0].strip())
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"}
                )
                return None
            if length < 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_content_length"}
                )
                return None
        if length > MAX_POST_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return None

        ct_headers = self.headers.get_all("Content-Type") or []
        if len(ct_headers) != 1:
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"ok": False, "error": "unsupported_media_type"},
            )
            return None
        media_type = ct_headers[0].split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._send_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"ok": False, "error": "unsupported_media_type"},
            )
            return None

        try:
            raw = self.rfile.read(length) if length > 0 else b""
        except TimeoutError:
            self.close_connection = True
            self._send_json(HTTPStatus.REQUEST_TIMEOUT, {"ok": False, "error": "timeout"})
            return None
        if len(raw) > MAX_POST_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": "payload_too_large"},
            )
            return None
        if not raw:
            if allow_empty:
                return {}
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
            return None
        if not isinstance(parsed, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_json"})
            return None
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            return

        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query, keep_blank_values=True)

        if path == "/":
            self._send_bytes(
                HTTPStatus.OK,
                self.server.ui_html_bytes,
                "text/html; charset=utf-8",
            )
            return

        if not path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
            return

        if not self._check_origin() or not self._check_auth(query):
            return

        if path == "/api/state":
            report = self.server.get_report()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "running": self.server.is_running,
                    "default_lang": self.server.default_lang,
                    "report": _report_to_dict(report),
                    "profiles": _serialize_profiles(self.server.profiles),
                    "lab_tests": _serialize_lab_tests(self.server.lab_tests),
                    "artifacts": self.server.get_artifacts(),
                },
            )
            return

        if path == "/api/report.txt":
            self._handle_report_txt(query)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    def _handle_report_txt(self, query: dict[str, list[str]]) -> None:
        if any(k != "lang" for k in query):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_query"})
            return
        langs = query.get("lang")
        if langs is None:
            lang = self.server.default_lang
        elif len(langs) == 1 and langs[0] in i18n.SUPPORTED_LANGS:
            lang = langs[0]
        else:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_lang"})
            return

        report = self.server.get_report()
        try:
            text = self.server.engine.format_text_report(report, lang=lang)
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "internal_error"})
            return
        report_dict = _report_to_dict(report)
        raw_code = str(report_dict.get("code") or "report")
        safe_code = _SAFE_CODE_RE.sub("", raw_code) or "report"
        self._send_bytes(
            HTTPStatus.OK,
            text.encode("utf-8"),
            "text/plain; charset=utf-8",
            extra_headers=[
                (
                    "Content-Disposition",
                    f'attachment; filename="oronix-doctor-{safe_code}.txt"',
                )
            ],
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_host():
            return
        if not self._check_origin():
            return

        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query, keep_blank_values=True)

        if not path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})
            return

        if not self._check_auth(query):
            return

        if path == "/api/run":
            self._handle_run()
            return
        if path == "/api/lab":
            self._handle_lab()
            return
        if path == "/api/shutdown":
            self._handle_shutdown()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not_found"})

    def _handle_run(self) -> None:
        body = self._read_json_body()
        if body is None:
            return
        if not set(body).issubset({"profile", "probe_ids", "lang"}):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_fields"})
            return

        lang = body.get("lang")
        if "lang" in body and lang not in i18n.SUPPORTED_LANGS:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_lang"})
            return

        profile = "all"
        probe_ids: list[str] | None = None
        if "profile" in body:
            profile_raw = body["profile"]
            if not isinstance(profile_raw, str) or profile_raw not in self.server.profiles:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_profile"})
                return
            profile = profile_raw
        if "probe_ids" in body:
            probe_ids_raw = body["probe_ids"]
            if (
                not isinstance(probe_ids_raw, list)
                or not probe_ids_raw
                or len(probe_ids_raw) > len(self.server.all_probe_ids)
                or any(
                    not isinstance(pid, str) or pid not in self.server.all_probe_ids
                    for pid in probe_ids_raw
                )
            ):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_probe_ids"})
                return
            probe_ids = list(dict.fromkeys(probe_ids_raw))

        try:
            outcome = self.server.run_and_store(profile=profile, probe_ids=probe_ids, lang=lang)
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "internal_error"})
            return
        if outcome is None:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "busy"})
            return
        report, artifacts = outcome
        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "report": _report_to_dict(report), "artifacts": artifacts},
        )

    def _handle_lab(self) -> None:
        body = self._read_json_body()
        if body is None:
            return
        if not set(body).issubset({"lab_id"}):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_fields"})
            return
        lab_id = body.get("lab_id")
        if not isinstance(lab_id, str) or lab_id not in self.server.lab_tests:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid_lab_id"})
            return

        if not self.server._run_lock.acquire(blocking=False):
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "busy"})
            return
        try:
            result = self.server.engine.run_lab_test(lab_id)
        except Exception:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "internal_error"})
            return
        finally:
            self.server._run_lock.release()
        self._send_json(HTTPStatus.OK, dict(result))

    def _handle_shutdown(self) -> None:
        body = self._read_json_body(allow_empty=True)
        if body is None:
            return
        self.server.shutdown_event.set()
        self._send_json(HTTPStatus.OK, {"ok": True, "status": "shutting_down"})
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def create_server(
    initial_report: Any,
    *,
    engine_mod: Any = None,
    schema_mod: Any = None,
    token: str | None = None,
    ui_html_path: Path | None = None,
    initial_artifacts: dict[str, str | None] | None = None,
    default_lang: str = i18n.DEFAULT_LANG,
) -> DoctorServer:
    """Create a bound 127.0.0.1:0 hardened DoctorServer."""
    return DoctorServer(
        initial_report,
        engine_mod=engine_mod,
        schema_mod=schema_mod,
        token=token,
        ui_html_path=ui_html_path,
        initial_artifacts=initial_artifacts,
        default_lang=default_lang,
    )
