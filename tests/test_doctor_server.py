#!/usr/bin/env python3
"""Unit tests for oronix-doctor Phase D1B (server, security, ui.html, i18n, cli)."""

from __future__ import annotations

import http.client
import io
import json
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCTOR_SRC = REPO_ROOT / "pkgs" / "doctor" / "src"
if str(DOCTOR_SRC) not in sys.path:
    sys.path.insert(0, str(DOCTOR_SRC))

from oronix_doctor import cli, i18n, server  # noqa: E402

EXPECTED_CSP = (
    "default-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "img-src 'self' data:; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

ALL_14_PROBES: tuple[str, ...] = (
    "janux.memfd_dup_ro",
    "janux.robust_list",
    "janux.pci_proc_net",
    "janux.execmod",
    "janux.glibc_identity",
    "gpu.device_nodes",
    "gpu.icd_zink_shim",
    "gpu.vulkan_egl_probe",
    "wayland.globals_dmabuf",
    "xwayland.display",
    "audio.pulse_tcp",
    "input.vinput_devices",
    "portal.dbus_chooser",
    "env.fonts_nix_sandbox",
)


@dataclass
class FakeProbeResult:
    id: str
    subsystem: str
    status: str = "PASS"
    duration_ms: int = 12
    summary: str = "ok"
    detail: str = ""
    remediation_id: str = "ok"
    remediation_en: str = ""
    remediation_zh: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subsystem": self.subsystem,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
            "detail": self.detail,
            "remediation_id": self.remediation_id,
            "remediation_en": self.remediation_en,
            "remediation_zh": self.remediation_zh,
            "metrics": dict(self.metrics),
        }


@dataclass
class FakeDoctorReport:
    profile: str = "all"
    code: str = "OX-A1B2C3"
    results: list[FakeProbeResult] = field(default_factory=list)
    host_facts: dict[str, Any] | None = None
    generated_at_utc: str = "2026-12-24T15:00:00Z"

    @property
    def counts(self) -> dict[str, int]:
        c = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0, "INFO": 0}
        for r in self.results:
            c[r.status] = c.get(r.status, 0) + 1
        return c

    @property
    def overall(self) -> str:
        c = self.counts
        if c["FAIL"] > 0:
            return "FAIL"
        if c["WARN"] > 0:
            return "WARN"
        return "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "doctor_version": "1.0.0",
            "generated_at_utc": self.generated_at_utc,
            "profile": self.profile,
            "code": self.code,
            "overall": self.overall,
            "counts": self.counts,
            "environment": {
                "arch": "aarch64",
                "kernel": "6.1.0",
                "python": "3.14.10",
                "wayland_display": "wayland-0",
                "x11_display": ":0",
                "vk_driver_files": "",
                "zink_enabled": False,
                "is_fake_root": True,
                "xdg_runtime_dir_ok": True,
            },
            "host_facts": self.host_facts,
            "results": [r.to_dict() for r in self.results],
        }


def make_sample_report(
    *,
    portal_status: str = "PASS",
    fail_gpu: bool = False,
    warn_ghost: bool = False,
    code: str = "OX-A1B2C3",
    profile: str = "all",
) -> FakeDoctorReport:
    results = [
        FakeProbeResult(id="janux.memfd_dup_ro", subsystem="janux", status="PASS", summary="seals ok"),
        FakeProbeResult(
            id="gpu.icd_zink_shim",
            subsystem="gpu",
            status="FAIL" if fail_gpu else "PASS",
            summary="libzinkkopper.so SIGSEGV on dlopen (RELR)" if fail_gpu else "icd ok",
            detail="dlopen exit -11" if fail_gpu else "",
            remediation_id="zinkkopper_relr_crash" if fail_gpu else "ok",
            remediation_zh=(
                "检测到 libzinkkopper.so 加载崩溃，请升级最新版 Oronix APK 或在实例设置 -> 图形模式暂时关闭 Zink。"
                if fail_gpu
                else ""
            ),
            remediation_en=(
                "libzinkkopper.so crashed on dlopen; upgrade Oronix APK or disable Zink in Instance Settings -> Graphics."
                if fail_gpu
                else ""
            ),
        ),
        FakeProbeResult(
            id="input.vinput_devices",
            subsystem="io",
            status="WARN" if warn_ghost else "PASS",
            summary="found uinput-fpc virtual input device without standard gamepad axes"
            if warn_ghost
            else "no ghost input",
            remediation_id="uinput_fpc_ghost" if warn_ghost else "ok",
        ),
        FakeProbeResult(
            id="portal.dbus_chooser",
            subsystem="portal",
            status=portal_status,
            summary="portal unreachable" if portal_status == "FAIL" else "dbus ok",
            remediation_id="portal_dbus_down" if portal_status == "FAIL" else "ok",
        ),
    ]
    return FakeDoctorReport(profile=profile, code=code, results=results)


class FakeSchemaModule:
    PROFILES: dict[str, tuple[str, ...]] = {
        "all": ALL_14_PROBES,
        "gpu": ("gpu.device_nodes", "gpu.icd_zink_shim", "gpu.vulkan_egl_probe"),
        "janux": ALL_14_PROBES[:5],
        "desktop": ("wayland.globals_dmabuf", "xwayland.display", "portal.dbus_chooser"),
        "net": ("env.fonts_nix_sandbox",),
    }
    LAB_TESTS: dict[str, dict[str, Any]] = {
        "vkcube": {"timeout_sec": 6},
        "glmark2": {"timeout_sec": 15},
        "audio_beep": {"timeout_sec": 5},
        "zenity_ime": {"timeout_sec": 30},
    }


class FakeEngineModule:
    ALL_PROBE_IDS = ALL_14_PROBES

    def __init__(self, report: FakeDoctorReport | None = None) -> None:
        self.next_report = report or make_sample_report()
        self.run_calls: list[tuple[str, list[str] | None]] = []
        self.lab_calls: list[str] = []
        self.format_calls: list[str] = []
        self.write_calls: list[str] = []
        self.child_calls: list[str] = []
        self.run_started = threading.Event()
        self.allow_run_finish: threading.Event | None = None

    def run_probes(
        self,
        profile: str = "all",
        probe_ids: list[str] | None = None,
        timeout_sec: float = 4.0,
        python_exe: str | None = None,
        runtime_dir: str | None = None,
    ) -> FakeDoctorReport:
        self.run_calls.append((profile, probe_ids))
        self.run_started.set()
        if self.allow_run_finish is not None:
            self.allow_run_finish.wait(timeout=5.0)
        return FakeDoctorReport(
            profile=profile if not probe_ids else "custom",
            code=self.next_report.code,
            results=list(self.next_report.results),
            host_facts=self.next_report.host_facts,
        )

    def run_probe_child(self, probe_id: str) -> dict[str, Any]:
        self.child_calls.append(probe_id)
        return FakeProbeResult(id=probe_id, subsystem="janux", status="PASS", summary="child ok").to_dict()

    def run_lab_test(self, lab_id: str, timeout_sec: float | None = None) -> dict[str, Any]:
        self.lab_calls.append(lab_id)
        return {
            "ok": True,
            "lab_id": lab_id,
            "status": "PASS",
            "exit_code": 0,
            "duration_ms": 123,
            "output": f"ran {lab_id}",
            "summary_en": f"{lab_id} ok",
            "summary_zh": f"{lab_id} 通过",
        }

    def format_text_report(self, report: FakeDoctorReport, lang: str = "zh-CN") -> str:
        self.format_calls.append(lang)
        return f"Oronix Doctor Report ({lang}) {report.code}\nOverall: {report.overall}\n"

    def write_doctor_artifacts(
        self,
        report: FakeDoctorReport,
        lang: str = "zh-CN",
        home_dir: str | None = None,
        runtime_dir: str | None = None,
    ) -> dict[str, str | None]:
        self.write_calls.append(lang)
        return {
            "text_path": "/home/user/oronix-doctor-latest.txt",
            "json_path": "/run/user/0/oronix-doctor.json",
        }


def raw_http_request(port: int, raw_bytes: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send raw HTTP bytes over loopback TCP (allows duplicate/missing headers)."""
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw_bytes)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    resp = b"".join(chunks)
    head, _, body = resp.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


class TestDoctorServer(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = FakeEngineModule(make_sample_report())
        self.srv = server.create_server(
            self.engine.next_report,
            engine_mod=self.engine,
            schema_mod=FakeSchemaModule,
            initial_artifacts={"text_path": "/home/user/oronix-doctor-latest.txt"},
        )
        self.thread = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3.0)

    def _req(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=5.0)
        try:
            hdrs = dict(headers or {})
            if "Host" not in hdrs:
                hdrs["Host"] = f"127.0.0.1:{self.srv.port}"
            if isinstance(body, str):
                body = body.encode("utf-8")
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.srv.token}"}
        if extra:
            h.update(extra)
        return h

    def _assert_security_headers(self, headers: dict[str, str]) -> None:
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(headers.get("content-security-policy"), EXPECTED_CSP)

    def test_token_entropy_and_root_page_public_without_token(self) -> None:
        self.assertRegex(self.srv.token, r"^[0-9a-f]{32}$")
        self.assertEqual(self.srv.url, f"http://127.0.0.1:{self.srv.port}/#token={self.srv.token}")

        status, hdrs, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        self._assert_security_headers(hdrs)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertNotIn(self.srv.token.encode("ascii"), body)

    def test_bearer_auth_and_query_token_forbidden(self) -> None:
        # Missing token -> 401
        status, hdrs, _ = self._req("GET", "/api/state")
        self.assertEqual(status, 401)
        self._assert_security_headers(hdrs)

        # Wrong token -> 401
        status, _, _ = self._req("GET", "/api/state", headers={"Authorization": "Bearer deadbeef"})
        self.assertEqual(status, 401)

        # ?token= without Authorization -> 401
        status, _, _ = self._req("GET", f"/api/state?token={self.srv.token}")
        self.assertEqual(status, 401)

        # ?token= even WITH valid Authorization -> still 401
        status, _, _ = self._req(
            "GET", f"/api/state?token={self.srv.token}", headers=self._auth_headers()
        )
        self.assertEqual(status, 401)

        # Valid Bearer -> 200
        status, hdrs, body = self._req("GET", "/api/state", headers=self._auth_headers())
        self.assertEqual(status, 200)
        self._assert_security_headers(hdrs)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertFalse(data["running"])
        self.assertEqual(data["default_lang"], "zh-CN")
        self.assertEqual(data["report"]["code"], "OX-A1B2C3")
        self.assertIn("gpu", data["profiles"])
        self.assertEqual({x["id"] for x in data["lab_tests"]}, set(FakeSchemaModule.LAB_TESTS))

    def test_non_ascii_bearer_returns_401_and_socket_timeout_prevents_slowloris(self) -> None:
        # Non-ASCII Authorization Bearer header must return 401 cleanly (never TypeError).
        non_ascii_req = (
            f"GET /api/state HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.srv.port}\r\n"
            f"Authorization: Bearer "
        ).encode("ascii") + b"\xe9\xe9\xe9\xe9\r\nConnection: close\r\n\r\n"
        status, hdrs, body = raw_http_request(self.srv.port, non_ascii_req)
        self.assertEqual(status, 401)
        self._assert_security_headers(hdrs)
        self.assertEqual(json.loads(body.decode("utf-8")), {"ok": False, "error": "unauthorized"})

        # Default socket timeout is 5.0s; test shortened timeout for partial Content-Length & partial headers.
        self.assertEqual(server._DoctorRequestHandler.timeout, 5.0)
        with mock.patch.object(server._DoctorRequestHandler, "timeout", 0.15):
            partial_body = (
                f"POST /api/run HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.srv.port}\r\n"
                f"Authorization: Bearer {self.srv.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 100\r\n\r\n"
                f'{{"pro'
            ).encode("ascii")
            with socket.create_connection(("127.0.0.1", self.srv.port), timeout=2.0) as sock:
                sock.settimeout(2.0)
                sock.sendall(partial_body)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            resp_raw = b"".join(chunks)
            head, _, body_raw = resp_raw.partition(b"\r\n\r\n")
            st = int(head.decode("latin-1").split("\r\n")[0].split()[1])
            self.assertEqual(st, 408)
            self.assertEqual(json.loads(body_raw.decode("utf-8")), {"ok": False, "error": "timeout"})

            # Half-sent request header must disconnect cleanly without hanging.
            with socket.create_connection(("127.0.0.1", self.srv.port), timeout=2.0) as sock2:
                sock2.settimeout(2.0)
                sock2.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1")
                self.assertEqual(sock2.recv(4096), b"")

    def test_host_dns_rebinding_protection(self) -> None:
        # Evil host on GET / -> 403
        status, hdrs, _ = self._req("GET", "/", headers={"Host": f"evil.com:{self.srv.port}"})
        self.assertEqual(status, 403)
        self._assert_security_headers(hdrs)

        # Evil host on API -> 403
        status, _, _ = self._req(
            "GET",
            "/api/state",
            headers=self._auth_headers({"Host": f"evil.com:{self.srv.port}"}),
        )
        self.assertEqual(status, 403)

        # Wrong port -> 403
        status, _, _ = self._req("GET", "/", headers={"Host": f"127.0.0.1:{self.srv.port + 1}"})
        self.assertEqual(status, 403)

        # Missing Host header (HTTP/1.0) -> 403
        status, _, _ = raw_http_request(self.srv.port, b"GET / HTTP/1.0\r\n\r\n")
        self.assertEqual(status, 403)

        # Duplicate Host headers -> 403
        dup_host = (
            f"GET / HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.srv.port}\r\n"
            f"Host: evil.com:{self.srv.port}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        status, _, _ = raw_http_request(self.srv.port, dup_host)
        self.assertEqual(status, 403)

        # localhost:<port> allowed -> 200
        status, _, _ = self._req(
            "GET",
            "/api/state",
            headers=self._auth_headers({"Host": f"localhost:{self.srv.port}"}),
        )
        self.assertEqual(status, 200)

    def test_origin_protection_cross_null_duplicate_and_valid(self) -> None:
        payload = b'{"profile":"gpu"}'
        base = self._auth_headers({"Content-Type": "application/json"})

        # Cross-origin -> 403
        status, _, _ = self._req(
            "POST", "/api/run", headers={**base, "Origin": "http://evil.com"}, body=payload
        )
        self.assertEqual(status, 403)

        # Origin: null -> 403
        status, _, _ = self._req(
            "POST", "/api/run", headers={**base, "Origin": "null"}, body=payload
        )
        self.assertEqual(status, 403)

        # Duplicate Origin headers -> 403
        dup_origin = (
            f"POST /api/run HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.srv.port}\r\n"
            f"Authorization: Bearer {self.srv.token}\r\n"
            f"Origin: http://127.0.0.1:{self.srv.port}\r\n"
            f"Origin: http://localhost:{self.srv.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + payload
        status, _, _ = raw_http_request(self.srv.port, dup_origin)
        self.assertEqual(status, 403)

        # Valid same-origin 127.0.0.1 -> 200
        status, _, body = self._req(
            "POST",
            "/api/run",
            headers={**base, "Origin": f"http://127.0.0.1:{self.srv.port}"},
            body=payload,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["report"]["profile"], "gpu")

        # Valid same-origin localhost -> 200
        status, _, _ = self._req(
            "POST",
            "/api/run",
            headers={**base, "Origin": f"http://localhost:{self.srv.port}"},
            body=payload,
        )
        self.assertEqual(status, 200)

        # Bad Origin also rejected on /api/lab and /api/shutdown
        status, _, _ = self._req(
            "POST",
            "/api/lab",
            headers={**base, "Origin": "http://evil.com"},
            body=b'{"lab_id":"vkcube"}',
        )
        self.assertEqual(status, 403)
        status, _, _ = self._req(
            "POST",
            "/api/shutdown",
            headers={**base, "Origin": "null"},
            body=b"{}",
        )
        self.assertEqual(status, 403)

    def test_payload_size_limit_content_type_and_whitelists(self) -> None:
        base = self._auth_headers({"Content-Type": "application/json"})

        # > 8192 bytes -> 413
        oversize = b'{"profile":"' + (b"a" * 8200) + b'"}'
        self.assertGreater(len(oversize), server.MAX_POST_BYTES)
        status, hdrs, _ = self._req("POST", "/api/run", headers=base, body=oversize)
        self.assertEqual(status, 413)
        self._assert_security_headers(hdrs)

        # Chunked transfer-encoding blocked -> 400
        chunked = (
            f"POST /api/run HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.srv.port}\r\n"
            f"Authorization: Bearer {self.srv.token}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
            f"11\r\n"
            f'{{"profile":"all"}}\r\n'
            f"0\r\n\r\n"
        ).encode("ascii")
        status, _, _ = raw_http_request(self.srv.port, chunked)
        self.assertEqual(status, 400)

        # Wrong Content-Type -> 415
        status, _, _ = self._req(
            "POST",
            "/api/run",
            headers=self._auth_headers({"Content-Type": "text/plain"}),
            body=b'{"profile":"all"}',
        )
        self.assertEqual(status, 415)

        # Unknown profile -> 400
        status, _, _ = self._req("POST", "/api/run", headers=base, body=b'{"profile":"evil"}')
        self.assertEqual(status, 400)

        # Unknown probe_id -> 400
        status, _, _ = self._req(
            "POST", "/api/run", headers=base, body=b'{"probe_ids":["evil.shell"]}'
        )
        self.assertEqual(status, 400)

        # Valid probe_ids -> 200
        status, _, body = self._req(
            "POST", "/api/run", headers=base, body=b'{"probe_ids":["gpu.device_nodes"]}'
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])
        self.assertEqual(self.engine.run_calls[-1], ("all", ["gpu.device_nodes"]))

        # Unknown lab_id -> 400
        status, _, _ = self._req("POST", "/api/lab", headers=base, body=b'{"lab_id":"sh"}')
        self.assertEqual(status, 400)

        # Valid lab_id -> 200
        status, _, body = self._req("POST", "/api/lab", headers=base, body=b'{"lab_id":"vkcube"}')
        self.assertEqual(status, 200)
        lab_data = json.loads(body.decode("utf-8"))
        self.assertTrue(lab_data["ok"])
        self.assertEqual(lab_data["lab_id"], "vkcube")
        self.assertEqual(self.engine.lab_calls, ["vkcube"])

    def test_single_flight_lock_returns_409_busy(self) -> None:
        self.engine.allow_run_finish = threading.Event()
        base = self._auth_headers({"Content-Type": "application/json"})

        first_result: dict[str, Any] = {}

        def _first() -> None:
            st, _, bd = self._req("POST", "/api/run", headers=base, body=b'{"profile":"all"}')
            first_result["status"] = st
            first_result["body"] = bd

        t = threading.Thread(target=_first)
        t.start()
        self.assertTrue(self.engine.run_started.wait(timeout=3.0))

        # /api/state reports running=True
        st_state, _, bd_state = self._req("GET", "/api/state", headers=self._auth_headers())
        self.assertEqual(st_state, 200)
        self.assertTrue(json.loads(bd_state.decode("utf-8"))["running"])

        # Concurrent /api/run -> 409 busy
        st2, _, bd2 = self._req("POST", "/api/run", headers=base, body=b'{"profile":"gpu"}')
        self.assertEqual(st2, 409)
        self.assertEqual(json.loads(bd2.decode("utf-8")), {"ok": False, "error": "busy"})

        # Concurrent /api/lab -> 409 busy
        st3, _, bd3 = self._req("POST", "/api/lab", headers=base, body=b'{"lab_id":"audio_beep"}')
        self.assertEqual(st3, 409)
        self.assertEqual(json.loads(bd3.decode("utf-8")), {"ok": False, "error": "busy"})

        self.engine.allow_run_finish.set()
        t.join(timeout=3.0)
        self.assertEqual(first_result.get("status"), 200)

        # Lock released -> next lab request succeeds
        st4, _, _ = self._req("POST", "/api/lab", headers=base, body=b'{"lab_id":"audio_beep"}')
        self.assertEqual(st4, 200)

    def test_report_txt_lang_validation_and_headers(self) -> None:
        status, hdrs, body = self._req("GET", "/api/report.txt", headers=self._auth_headers())
        self.assertEqual(status, 200)
        self._assert_security_headers(hdrs)
        self.assertEqual(hdrs.get("content-type"), "text/plain; charset=utf-8")
        self.assertEqual(
            hdrs.get("content-disposition"),
            'attachment; filename="oronix-doctor-OX-A1B2C3.txt"',
        )
        self.assertIn("zh-CN", body.decode("utf-8"))

        status, _, body_en = self._req(
            "GET", "/api/report.txt?lang=en", headers=self._auth_headers()
        )
        self.assertEqual(status, 200)
        self.assertIn("(en)", body_en.decode("utf-8"))

        status, _, _ = self._req("GET", "/api/report.txt?lang=fr", headers=self._auth_headers())
        self.assertEqual(status, 400)

        status, _, _ = self._req(
            "GET", f"/api/report.txt?token={self.srv.token}", headers=self._auth_headers()
        )
        self.assertEqual(status, 401)

        # Server with default_lang="en" propagates default_lang to /api/state and /api/report.txt.
        en_srv = server.create_server(
            self.engine.next_report,
            engine_mod=self.engine,
            schema_mod=FakeSchemaModule,
            default_lang="en",
        )
        en_th = threading.Thread(target=en_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        en_th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", en_srv.port, timeout=5.0)
            try:
                auth_h = {"Host": f"127.0.0.1:{en_srv.port}", "Authorization": f"Bearer {en_srv.token}"}
                conn.request("GET", "/api/state", headers=auth_h)
                r_st = conn.getresponse()
                st_data = json.loads(r_st.read().decode("utf-8"))
                self.assertEqual(r_st.status, 200)
                self.assertEqual(st_data["default_lang"], "en")

                conn.request("GET", "/api/report.txt", headers=auth_h)
                r_txt = conn.getresponse()
                txt_body = r_txt.read().decode("utf-8")
                self.assertEqual(r_txt.status, 200)
                self.assertIn("(en)", txt_body)
            finally:
                conn.close()
        finally:
            en_srv.shutdown()
            en_srv.server_close()
            en_th.join(timeout=3.0)

    def test_shutdown_endpoint_stops_server(self) -> None:
        base = self._auth_headers({"Content-Type": "application/json"})
        status, hdrs, body = self._req("POST", "/api/shutdown", headers=base, body=b"{}")
        self.assertEqual(status, 200)
        self._assert_security_headers(hdrs)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])
        self.assertTrue(self.srv.shutdown_event.is_set())
        self.thread.join(timeout=3.0)
        self.assertFalse(self.thread.is_alive())


class TestUiHtmlAndI18nContract(unittest.TestCase):
    def test_ui_html_static_security_contract(self) -> None:
        ui_path = DOCTOR_SRC / "oronix_doctor" / "ui.html"
        html = ui_path.read_text(encoding="utf-8")

        self.assertIn("history.replaceState", html)
        self.assertIn('"Authorization": "Bearer "', html)
        self.assertNotIn("?token=", html)
        # Zero external CDN or http(s) links
        self.assertNotRegex(html, r"https?://")
        # Zero unsafe DOM HTML injection APIs
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("insertAdjacentHTML", html)
        self.assertNotIn("document.write", html)
        # Key UI capabilities present
        self.assertIn("host_facts", html)
        self.assertIn("viewLab", html)
        self.assertIn("reportModal", html)
        self.assertIn("prefers-color-scheme: dark", html)
        self.assertIn("data.default_lang", html)
        self.assertIn("if (!resp.ok)", html)
        self.assertNotIn("wayland_down", html)
        self.assertNotIn("pulse_down", html)

    def test_i18n_covers_all_frozen_ids(self) -> None:
        for pid in ALL_14_PROBES:
            self.assertIn(pid, i18n.PROBE_TITLES)
            self.assertTrue(i18n.get_probe_title(pid, "zh-CN"))
            self.assertTrue(i18n.get_probe_title(pid, "en"))
        for sub in ("janux", "gpu", "display", "io", "portal", "env"):
            self.assertIn(sub, i18n.SUBSYSTEM_NAMES)
        for lid in ("vkcube", "glmark2", "audio_beep", "zenity_ime"):
            self.assertIn(lid, i18n.LAB_INFO)
        self.assertNotIn("vkcube-wayland", i18n.LAB_INFO["vkcube"]["title_en"])
        self.assertNotIn("vkcube-wayland", i18n.LAB_INFO["vkcube"]["title_zh"])
        for rem in (
            "memfd_fix_upgrade",
            "moz_shm_no_seals_conflict",
            "zinkkopper_relr_crash",
            "panvk_sync_file_fd_leak",
            "uinput_fpc_ghost",
            "portal_dbus_down",
            "nix_cache_hijacked",
            "wayland_connect_failed",
            "pulse_connect_failed",
        ):
            self.assertTrue(i18n.get_remediation(rem, "zh-CN"))
            self.assertTrue(i18n.get_remediation(rem, "en"))
        for dead in ("wayland_down", "pulse_down", "probe_crashed", "fonts_cjk_missing"):
            self.assertNotIn(dead, i18n.REMEDIATIONS)


class _FakeTTYStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestDoctorCLI(unittest.TestCase):
    def test_terminal_summary_strictly_fits_48_columns_cjk_and_en(self) -> None:
        report = make_sample_report(fail_gpu=True, warn_ghost=True)
        artifacts = {"text_path": "/home/user/oronix-doctor-latest.txt"}
        for lang in ("zh-CN", "en"):
            for color in (False, True):
                rendered = cli.render_terminal_summary(
                    report,
                    lang=lang,
                    color=color,
                    width=48,
                    artifacts=artifacts,
                    env={"HOME": "/home/user"},
                )
                self.assertIn("OX-A1B2C3", rendered)
                for raw_line in rendered.splitlines():
                    plain = ANSI_RE.sub("", raw_line)
                    w = cli.display_width(plain)
                    self.assertLessEqual(
                        w,
                        48,
                        f"Line exceeded 48 cols (width={w}, lang={lang}): {plain!r}",
                    )

    def test_cli_exit_codes_no_color_and_output_file(self) -> None:
        # PASS -> exit 0
        eng_ok = FakeEngineModule(make_sample_report(fail_gpu=False))
        out = _FakeTTYStringIO()
        rc = cli.main(
            ["--cli", "--lang", "zh-CN"],
            engine_mod=eng_ok,
            schema_mod=FakeSchemaModule,
            stdout=out,
            stderr=io.StringIO(),
            env={"NO_COLOR": "1", "HOME": "/home/user"},
        )
        self.assertEqual(rc, 0)
        self.assertNotIn("\033[", out.getvalue())

        # FAIL -> exit 1 + writes --output
        eng_fail = FakeEngineModule(make_sample_report(fail_gpu=True))
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "report.txt"
            out2 = io.StringIO()
            rc2 = cli.main(
                ["--cli", "--lang", "en", "--output", str(out_file)],
                engine_mod=eng_fail,
                schema_mod=FakeSchemaModule,
                stdout=out2,
                stderr=io.StringIO(),
                env={},
            )
            self.assertEqual(rc2, 1)
            self.assertIn("OX-A1B2C3", out_file.read_text(encoding="utf-8"))

    def test_json_and_probe_child_modes(self) -> None:
        eng = FakeEngineModule(make_sample_report(fail_gpu=True))
        out = io.StringIO()
        rc = cli.main(
            ["--json", "--profile", "gpu"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            stdout=out,
            stderr=io.StringIO(),
            env={},
        )
        self.assertEqual(rc, 1)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["code"], "OX-A1B2C3")
        self.assertEqual(parsed["profile"], "gpu")

        out_child = io.StringIO()
        rc_child = cli.main(
            ["--probe-child", "janux.memfd_dup_ro"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            stdout=out_child,
            stderr=io.StringIO(),
            env={},
        )
        self.assertEqual(rc_child, 0)
        self.assertEqual(json.loads(out_child.getvalue())["id"], "janux.memfd_dup_ro")
        self.assertEqual(eng.child_calls, ["janux.memfd_dup_ro"])

    def test_webui_portal_ok_calls_xdg_open_and_supports_rerun(self) -> None:
        eng = FakeEngineModule(make_sample_report(portal_status="PASS"))
        opened_urls: list[tuple[str, float]] = []

        def fake_open(url: str, timeout: float) -> bool:
            opened_urls.append((url, timeout))
            return True

        out = io.StringIO()
        rc = cli.main(
            ["--lang", "zh-CN"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            open_uri_fn=fake_open,
            stdout=out,
            stderr=io.StringIO(),
            stdin=io.StringIO("r\nq\n"),
            env={},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(opened_urls), 1)
        self.assertRegex(opened_urls[0][0], r"^http://127\.0\.0\.1:\d+/#token=[0-9a-f]{32}$")
        self.assertEqual(opened_urls[0][1], cli.XDG_OPEN_TIMEOUT_SEC)
        self.assertEqual(len(eng.run_calls), 2)
        # URL appears alone on an unindented line
        self.assertIn(opened_urls[0][0], out.getvalue().splitlines())

    def test_webui_portal_fail_skips_xdg_open_and_prints_fallback(self) -> None:
        eng = FakeEngineModule(make_sample_report(portal_status="FAIL"))
        opened: list[str] = []

        def fake_open(url: str, timeout: float) -> bool:
            opened.append(url)
            return True

        out = io.StringIO()
        rc = cli.main(
            ["--lang", "zh-CN"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            open_uri_fn=fake_open,
            stdout=out,
            stderr=io.StringIO(),
            stdin=io.StringIO("q\n"),
            env={},
        )
        self.assertEqual(rc, 1)
        self.assertEqual(opened, [])
        text = out.getvalue()
        self.assertIn(i18n.t_cli("fallback_line1", "zh-CN"), text)
        self.assertIn(i18n.t_cli("fallback_line2", "zh-CN"), text)
        self.assertIn(i18n.t_cli("fallback_line3", "zh-CN"), text)
        self.assertNotIn("Traceback", text)
        url_lines = [ln for ln in text.splitlines() if ln.startswith("http://127.0.0.1:")]
        self.assertEqual(len(url_lines), 1)

    def test_webui_xdg_open_timeout_degrades_gracefully(self) -> None:
        eng = FakeEngineModule(make_sample_report(portal_status="PASS"))

        def slow_open(url: str, timeout: float) -> bool:
            raise subprocess.TimeoutExpired(cmd=["xdg-open", url], timeout=timeout)

        out = io.StringIO()
        err = io.StringIO()
        rc = cli.main(
            ["--lang", "en"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            open_uri_fn=slow_open,
            stdout=out,
            stderr=err,
            stdin=io.StringIO("q\n"),
            env={},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue(), "")
        text = out.getvalue()
        self.assertNotIn("Traceback", text)
        self.assertIn(i18n.t_cli("fallback_line1", "en"), text)
        self.assertTrue(any(ln.startswith("http://127.0.0.1:") for ln in text.splitlines()))

    def test_no_browser_and_invalid_cli_filters(self) -> None:
        eng = FakeEngineModule(make_sample_report(portal_status="PASS"))
        opened: list[str] = []
        out = io.StringIO()
        rc = cli.main(
            ["--no-browser", "--probe", "gpu.device_nodes"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            open_uri_fn=lambda url, t: (opened.append(url) or True),
            stdout=out,
            stderr=io.StringIO(),
            stdin=io.StringIO("q\n"),
            env={},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(opened, [])
        self.assertEqual(eng.run_calls[-1], ("all", ["gpu.device_nodes"]))

        err = io.StringIO()
        rc_bad_prof = cli.main(
            ["--cli", "--profile", "nonexistent"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            stdout=io.StringIO(),
            stderr=err,
            env={},
        )
        self.assertEqual(rc_bad_prof, 2)
        self.assertIn("Unknown profile", err.getvalue())

        err2 = io.StringIO()
        rc_bad_probe = cli.main(
            ["--cli", "--probe", "evil.cmd"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            stdout=io.StringIO(),
            stderr=err2,
            env={},
        )
        self.assertEqual(rc_bad_probe, 2)
        self.assertIn("Unknown probe", err2.getvalue())

    def test_dynamic_terminal_width_clamps_and_avoids_mobile_wrap(self) -> None:
        buf = io.StringIO()
        self.assertEqual(cli.detect_terminal_width(buf, {}), cli.TERMINAL_WIDTH)
        self.assertEqual(cli.detect_terminal_width(buf, {"COLUMNS": "43"}), 43)
        self.assertEqual(cli.detect_terminal_width(buf, {"COLUMNS": "120"}), cli.TERMINAL_WIDTH)
        self.assertEqual(cli.detect_terminal_width(buf, {"COLUMNS": "12"}), cli.MIN_TERMINAL_WIDTH)
        self.assertEqual(cli.detect_terminal_width(buf, {"COLUMNS": "bad"}), cli.TERMINAL_WIDTH)

        eng = FakeEngineModule(make_sample_report(portal_status="FAIL"))
        out = io.StringIO()
        rc = cli.main(
            ["--cli", "--lang", "zh-CN"],
            engine_mod=eng,
            schema_mod=FakeSchemaModule,
            stdout=out,
            stderr=io.StringIO(),
            env={"COLUMNS": "40", "NO_COLOR": "1"},
        )
        self.assertEqual(rc, 1)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "=" * 40)
        for ln in lines:
            self.assertLessEqual(cli.display_width(ln), 40, f"exceeded 40 cols: {ln!r}")


if __name__ == "__main__":
    unittest.main()
