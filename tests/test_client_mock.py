"""Mock HTTP server tests for basalt_flex_governor.client."""
from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from basalt_flex_governor.client import BasaltClient, is_loopback_url


class _MockServer:
    def __init__(self) -> None:
        self.expected_key: str | None = "secret-test-key"
        self.next_grow_response: tuple[int, dict[str, Any]] = (200, {"status": "applied", "added_bytes": 60 << 20})
        self.grow_delay_s: float = 0.0
        self.raw_override: tuple[int, bytes] | None = None
        self.recorded: list[tuple[str, str, dict[str, Any] | None, str | None]] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                body = json.dumps(obj).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass

            def _check_auth(self) -> bool:
                if not outer.expected_key:
                    return True
                auth = self.headers.get("Authorization") or ""
                if auth == f"Bearer {outer.expected_key}":
                    return True
                self._send_json(401, {"error": {"type": "authentication_error", "message": "unauthorized"}})
                return False

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization")
                outer.recorded.append(("GET", self.path, None, auth))
                if outer.raw_override is not None:
                    code, raw = outer.raw_override
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if not self._check_auth():
                    return
                if self.path == "/v1/status":
                    self._send_json(200, {"service": "basalt", "loaded": True, "ram": {"engine_id": "1.1"}})
                    return
                self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                auth = self.headers.get("Authorization")
                outer.recorded.append(("POST", self.path, body, auth))
                if not self._check_auth():
                    return
                if self.path == "/v1/ram/grow":
                    if outer.grow_delay_s > 0:
                        time.sleep(outer.grow_delay_s)
                    code, obj = outer.next_grow_response
                    self._send_json(code, obj)
                    return
                if self.path == "/v1/ram":
                    self._send_json(200, {"status": "ok", "resident_budget_mib": body.get("resident_budget_mib")})
                    return
                if self.path == "/v1/vram":
                    self._send_json(202, {"status": "pending", "reserve_mib": body.get("reserve_mib")})
                    return
                self._send_json(404, {"error": {"message": "not found"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


class TestBasaltClient(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = _MockServer()

    def tearDown(self) -> None:
        self.mock.close()

    def test_strict_loopback_validation(self) -> None:
        for good in (
            "http://127.0.0.1:8080",
            "https://localhost:8080",
            "http://[::1]:8080",
            "http://LOCALHOST:9000",
        ):
            self.assertTrue(is_loopback_url(good), good)

        for bad in (
            "http://0.0.0.0:8080",
            "http://127.0.0.2:8080",
            "http://192.0.2.5:8080",
            "http://localhost.evil.example:8080",
            "http://example.com:8080",
            "ftp://127.0.0.1:8080",
            "not-a-url",
        ):
            self.assertFalse(is_loopback_url(bad), bad)

    def test_status_and_auth_header(self) -> None:
        client = BasaltClient(self.mock.url, api_key="secret-test-key")
        resp = client.get_status()
        self.assertTrue(resp.ok)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["service"], "basalt")  # type: ignore[index]

        # Wrong key -> 401 with parsed JSON body
        bad_client = BasaltClient(self.mock.url, api_key="wrong")
        resp_401 = bad_client.get_status()
        self.assertFalse(resp_401.ok)
        self.assertEqual(resp_401.status_code, 401)
        self.assertIsNotNone(resp_401.data)

    def test_post_ram_grow_statuses_and_pre_send_guards(self) -> None:
        # Refused before network when non-loopback or missing API key
        remote = BasaltClient("http://192.0.2.10:8080", api_key="secret-test-key")
        r_nonloop = remote.post_ram_grow(engine_id="1.1", request_epoch=1, slot_epoch=1, delta_mib=64)
        self.assertEqual(r_nonloop.error, "non_loopback_refused")
        self.assertEqual(r_nonloop.status_code, 0)

        no_auth = BasaltClient(self.mock.url, api_key=None)
        r_noauth = no_auth.post_ram_grow(engine_id="1.1", request_epoch=1, slot_epoch=1, delta_mib=64)
        self.assertEqual(r_noauth.error, "auth_required")
        self.assertEqual(len(self.mock.recorded), 0)

        # 200 applied, 403, 409 refused, 503 unknown
        client = BasaltClient(self.mock.url, api_key="secret-test-key")
        for code, payload in (
            (200, {"status": "applied"}),
            (403, {"status": "local_auth_required"}),
            (409, {"status": "refused", "reason": "floor"}),
            (503, {"status": "unknown", "reason": "no_reply"}),
        ):
            self.mock.next_grow_response = (code, payload)
            resp = client.post_ram_grow(engine_id="1.1", request_epoch=2, slot_epoch=3, delta_mib=64)
            self.assertEqual(resp.status_code, code)
            self.assertEqual(resp.data, payload)

    def test_post_ram_and_vram_payloads(self) -> None:
        client = BasaltClient(self.mock.url, api_key="secret-test-key")
        r1 = client.post_ram_shrink_mid(resident_budget_mib=1536, step_mib=512, engine_id="1.1")
        self.assertEqual(r1.status_code, 200)
        r2 = client.post_ram_idle(resident_budget_mib=2560, engine_id="1.1")
        self.assertEqual(r2.status_code, 200)
        r3 = client.post_vram(reserve_mib=2048, engine_id="1.1", evict="auto", margin_mib=512)
        self.assertEqual(r3.status_code, 202)
        self.assertEqual(r3.data["status"], "pending")  # type: ignore[index]
        bodies = [row[2] for row in self.mock.recorded]
        self.assertEqual(bodies, [
            {"resident_budget_mib": 1536, "mid_decode": True, "step_mib": 512, "engine_id": "1.1"},
            {"resident_budget_mib": 2560, "if_idle": True, "engine_id": "1.1"},
            {"reserve_mib": 2048, "engine_id": "1.1", "evict": "auto", "margin_mib": 512},
        ])
        self.assertIs(bodies[0]["mid_decode"], True)
        self.assertIs(bodies[1]["if_idle"], True)
        for body in bodies:
            for name, value in body.items():
                if name.endswith("_mib"):
                    self.assertIs(type(value), int)

    def test_timeout_and_invalid_json_handled_safely(self) -> None:
        self.mock.grow_delay_s = 0.4
        client = BasaltClient(self.mock.url, api_key="secret-test-key", grow_timeout_s=0.1)
        resp_to = client.post_ram_grow(engine_id="1.1", request_epoch=1, slot_epoch=1, delta_mib=64)
        self.assertEqual(resp_to.status_code, 0)
        self.assertEqual(resp_to.error, "timeout")

        self.mock.grow_delay_s = 0.0
        self.mock.raw_override = (200, b"not-json-body")
        resp_bad = client.get_status()
        self.assertEqual(resp_bad.status_code, 200)
        self.assertEqual(resp_bad.error, "invalid_json")

        self.mock.raw_override = (200, b"[1, 2, 3]")
        resp_arr = client.get_status()
        self.assertEqual(resp_arr.error, "non_object_json")

    def test_connect_refused_distinguished_from_post_send_errors(self) -> None:
        # Mock opener raising URLError(ConnectionRefusedError) -> connect_refused
        class _RefusedOpener:
            def open(self, req, timeout=None):
                import urllib.error

                raise urllib.error.URLError(ConnectionRefusedError(10061, "connection refused"))

        client = BasaltClient(self.mock.url, api_key="secret-test-key", opener=_RefusedOpener())  # type: ignore[arg-type]
        resp = client.post_ram_grow(engine_id="1.1", request_epoch=1, slot_epoch=1, delta_mib=64)
        self.assertEqual(resp.status_code, 0)
        self.assertEqual(resp.error, "connect_refused")

        # Post-send reset stays connection_error (ambiguous -> unknown_lock in policy)
        class _ResetOpener:
            def open(self, req, timeout=None):
                raise ConnectionResetError("peer reset mid-response")

        client2 = BasaltClient(self.mock.url, api_key="secret-test-key", opener=_ResetOpener())  # type: ignore[arg-type]
        resp2 = client2.post_ram_grow(engine_id="1.1", request_epoch=1, slot_epoch=1, delta_mib=64)
        self.assertEqual(resp2.status_code, 0)
        self.assertTrue((resp2.error or "").startswith("connection_error:"))

    def test_adopt_base_url_once_is_single_shot_and_loopback_only(self) -> None:
        client = BasaltClient("http://127.0.0.1:8080")
        self.assertFalse(client.adopt_base_url_once("http://192.0.2.5:18080"))
        self.assertEqual(client.base_url, "http://127.0.0.1:8080")
        self.assertTrue(client.adopt_base_url_once("http://127.0.0.1:18080/"))
        self.assertEqual(client.base_url, "http://127.0.0.1:18080")
        # Second adoption attempt must be ignored
        self.assertFalse(client.adopt_base_url_once("http://127.0.0.1:9999"))
        self.assertEqual(client.base_url, "http://127.0.0.1:18080")

    def test_g6_oversize_response_with_content_length_returns_response_too_large(self) -> None:
        oversize_body = b"{" + b"a" * ((1 << 20) + 1024) + b"}"
        self.mock.raw_override = (200, oversize_body)
        client = BasaltClient(self.mock.url, api_key="secret-test-key")
        resp = client.get_status()
        self.assertFalse(resp.ok)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.error, "response_too_large")


if __name__ == "__main__":
    unittest.main()
