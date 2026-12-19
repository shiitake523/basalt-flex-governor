"""Standard-library urllib HTTP client for basalt-flex control endpoints."""
from __future__ import annotations

import errno
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from basalt_flex_governor import __version__

_MAX_RESPONSE_BYTES = 1 << 20  # 1 MiB safety cap for control/status JSON payloads
_STRICT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_WINERROR_CONNREFUSED = 10061


def _is_connect_refused(exc: BaseException) -> bool:
    """Return True when an exception indicates pre-connection refusal (never reached server)."""
    if isinstance(exc, ConnectionRefusedError):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) == _WINERROR_CONNREFUSED:
            return True
        if getattr(exc, "errno", None) == errno.ECONNREFUSED:
            return True
    return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def validate_base_url(url: str) -> str:
    """Only bare HTTP(S) origins. Reject ambiguous authorities before urllib sees them."""
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) >= 127 or c in "?#@\\" for c in url):
        raise ValueError("invalid server URL")
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port
    if not host or parts.scheme not in ("http", "https") or parts.path not in ("", "/") or port == 0:
        raise ValueError("invalid server origin")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    if parts.netloc.lower() != authority or "%" in authority:
        raise ValueError("invalid server authority")
    return f"{parts.scheme}://{authority}"


def is_loopback_url(url: str) -> bool:
    try:
        return urllib.parse.urlsplit(validate_base_url(url)).hostname in _STRICT_LOOPBACK_HOSTS
    except ValueError:
        return False


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response wrapper (never raises on network/HTTP/JSON errors)."""

    status_code: int
    data: dict[str, Any] | None
    raw_text: str
    error: str | None
    started_at: float
    elapsed_ms: float

    @property
    def ok(self) -> bool:
        return self.error is None and 200 <= self.status_code < 300


class BasaltClient:
    """Minimal, zero-dependency HTTP client targeting basalt-flex APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_s: float = 5.0,
        grow_timeout_s: float = 35.0,
        clock: Callable[[], float] = time.monotonic,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self.before_post: Callable[[], bool] | None = None
        self._url_lock = threading.Lock()
        self._base_url = validate_base_url(base_url)
        self._url_adopted = False
        self.api_key = api_key if api_key else None
        self.timeout_s = timeout_s
        self.grow_timeout_s = grow_timeout_s
        self._clock = clock
        # Bypass system/environment HTTP proxies so local loopback calls stay local.
        self._opener = opener if opener is not None else urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirectHandler()
        )

    @property
    def base_url(self) -> str:
        with self._url_lock:
            return self._base_url

    def adopt_base_url_once(self, new_url: str) -> bool:
        """Thread-safely adopt a discovered loopback base URL at most once."""
        if not is_loopback_url(new_url):
            return False
        with self._url_lock:
            if self._url_adopted:
                return False
            self._base_url = validate_base_url(new_url)
            self._url_adopted = True
            return True

    @property
    def is_loopback(self) -> bool:
        return is_loopback_url(self.base_url)

    def _headers(self, *, has_body: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"basalt-flex-governor/{__version__}",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> HttpResponse:
        started_at = self._clock()
        url = f"{self.base_url}{path}"
        body_bytes: bytes | None = None
        if payload is not None:
            body_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url=url,
            data=body_bytes,
            headers=self._headers(has_body=body_bytes is not None),
            method=method,
        )
        eff_timeout = self.timeout_s if timeout_s is None else timeout_s
        try:
            if method == "POST" and self.before_post is not None and not self.before_post():
                return HttpResponse(0, None, "", "post_cancelled", started_at, 0.0)
            with self._opener.open(req, timeout=eff_timeout) as resp:
                code = int(getattr(resp, "status", resp.getcode()))
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    elapsed_ms = (self._clock() - started_at) * 1000.0
                    return HttpResponse(code, None, "", "response_too_large", started_at, elapsed_ms)
                length = resp.headers.get("Content-Length")
                if length is not None and int(length) != len(raw):
                    raise http.client.IncompleteRead(raw)
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            try:
                raw = exc.read(_MAX_RESPONSE_BYTES + 1) if exc.fp is not None else b""
            except (OSError, http.client.HTTPException):
                raw = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (TimeoutError, socket.timeout):
            elapsed_ms = (self._clock() - started_at) * 1000.0
            return HttpResponse(0, None, "", "timeout", started_at, elapsed_ms)
        except urllib.error.URLError as exc:
            elapsed_ms = (self._clock() - started_at) * 1000.0
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return HttpResponse(0, None, "", "timeout", started_at, elapsed_ms)
            if isinstance(reason, BaseException) and _is_connect_refused(reason):
                return HttpResponse(0, None, "", "connect_refused", started_at, elapsed_ms)
            return HttpResponse(0, None, "", f"connection_error:{type(reason).__name__}", started_at, elapsed_ms)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            elapsed_ms = (self._clock() - started_at) * 1000.0
            if _is_connect_refused(exc):
                return HttpResponse(0, None, "", "connect_refused", started_at, elapsed_ms)
            return HttpResponse(0, None, "", f"connection_error:{type(exc).__name__}", started_at, elapsed_ms)

        elapsed_ms = (self._clock() - started_at) * 1000.0
        if len(raw) > _MAX_RESPONSE_BYTES:
            return HttpResponse(code, None, "", "response_too_large", started_at, elapsed_ms)
        try:
            raw_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return HttpResponse(code, None, "", "invalid_utf8", started_at, elapsed_ms)
        if not raw_text.strip():
            return HttpResponse(code, None, raw_text, "empty_body", started_at, elapsed_ms)
        try:
            parsed = json.loads(raw_text)
        except (ValueError, RecursionError):
            return HttpResponse(code, None, raw_text, "invalid_json", started_at, elapsed_ms)
        if not isinstance(parsed, dict):
            return HttpResponse(code, None, raw_text, "non_object_json", started_at, elapsed_ms)
        return HttpResponse(code, parsed, raw_text, None, started_at, elapsed_ms)

    def get_health(self) -> HttpResponse:
        return self._request("GET", "/health")

    def get_status(self) -> HttpResponse:
        return self._request("GET", "/v1/status")

    def post_ram_shrink_mid(self, *, resident_budget_mib: int, step_mib: int, engine_id: str) -> HttpResponse:
        payload = {
            "resident_budget_mib": int(resident_budget_mib),
            "mid_decode": True,
            "step_mib": int(step_mib),
            "engine_id": str(engine_id),
        }
        return self._request("POST", "/v1/ram", payload=payload)

    def post_ram_idle(self, *, resident_budget_mib: int, engine_id: str) -> HttpResponse:
        payload = {
            "resident_budget_mib": int(resident_budget_mib),
            "if_idle": True,
            "engine_id": str(engine_id),
        }
        return self._request("POST", "/v1/ram", payload=payload)

    def post_ram_grow(
        self,
        *,
        engine_id: str,
        request_epoch: int,
        slot_epoch: int,
        delta_mib: int,
    ) -> HttpResponse:
        """Send POST /v1/ram/grow strictly when loopback and API key auth are satisfied."""
        started_at = self._clock()
        if not self.is_loopback:
            return HttpResponse(0, None, "", "non_loopback_refused", started_at, 0.0)
        if not self.api_key:
            return HttpResponse(0, None, "", "auth_required", started_at, 0.0)
        payload = {
            "engine_id": str(engine_id),
            "request_epoch": int(request_epoch),
            "slot_epoch": int(slot_epoch),
            "delta_mib": int(delta_mib),
        }
        return self._request("POST", "/v1/ram/grow", payload=payload, timeout_s=self.grow_timeout_s)

    def post_vram(
        self,
        *,
        reserve_mib: int | None,
        engine_id: str,
        evict: str | None = "auto",
        margin_mib: int | None = None,
    ) -> HttpResponse:
        payload: dict[str, Any] = {
            "reserve_mib": reserve_mib,
            "engine_id": str(engine_id),
        }
        if evict is not None:
            payload["evict"] = str(evict)
        if margin_mib is not None:
            payload["margin_mib"] = int(margin_mib)
        return self._request("POST", "/v1/vram", payload=payload)
