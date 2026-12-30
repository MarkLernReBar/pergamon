"""Publisher backoff behavior: explicit Retry-After cooldowns end to end.

Real-server tests run the actual HttpGateway against a loopback HTTP server with
deterministic request counts and clock timings. The loopback monkeypatch of
``ensure_allowed_url`` is test-scoped only; the shipped HTTPS allow-list is untouched.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx
import pytest

import pergamon.http as http_module
from pergamon.errors import UnsafeUpstreamURL, UpstreamRateLimited
from pergamon.http import HttpGateway


def _allow_loopback_only(
    url: str,
    allowed_hosts: tuple[str, ...],
    *,
    allow_http: bool = False,
    allow_nonstandard_ports: bool = False,
) -> str:
    parsed_url = urlsplit(url)
    if parsed_url.scheme != "http" or parsed_url.hostname not in {"127.0.0.1", "localhost"}:
        raise UnsafeUpstreamURL(f"Test gateway only reaches the loopback server: {url}")
    return url


@pytest.fixture
def loopback_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_module, "ensure_allowed_url", _allow_loopback_only)


class _ScriptedServer:
    """Single-threaded-script loopback HTTP server with arrival timestamps."""

    def __init__(self, responder: Callable[[BaseHTTPRequestHandler], None]) -> None:
        self.request_times: list[float] = []
        lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with lock:
                    outer.request_times.append(time.monotonic())
                responder(self)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/feed"

    @property
    def request_count(self) -> int:
        return len(self.request_times)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _json_response(handler: BaseHTTPRequestHandler, status: int, headers: dict[str, str]) -> None:
    body = json.dumps({"ok": not 400 <= status < 600}).encode()
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


async def _loopback_gateway(settings: object) -> HttpGateway:
    return HttpGateway(
        settings,  # type: ignore[arg-type]
        transport=httpx.AsyncHTTPTransport(),
        resolve_dns=False,
    )


async def test_integer_retry_after_is_waited_in_full_before_retry(
    settings, loopback_allowlist: None
) -> None:
    """Reproduces the premature retry: Retry-After: 15 used to be capped at 10s."""
    calls = [0]

    def responder(request: BaseHTTPRequestHandler) -> None:
        calls[0] += 1
        if calls[0] == 1:
            _json_response(request, 429, {"Retry-After": "15"})
            return
        _json_response(request, 200, {})

    server = _ScriptedServer(responder)
    gateway = await _loopback_gateway(settings)
    try:
        result = await gateway.get(server.url, allowed_hosts=("127.0.0.1",))
    finally:
        await gateway.close()
        server.close()

    assert result.status_code == 200
    assert server.request_count == 2
    gap = server.request_times[1] - server.request_times[0]
    assert gap >= 15.0


async def test_http_date_retry_after_is_waited_in_full(settings, loopback_allowlist: None) -> None:
    """Reproduces the premature retry: a future HTTP date used to be capped at 10s."""
    served_429 = [False]

    def responder(request: BaseHTTPRequestHandler) -> None:
        if not served_429[0]:
            served_429[0] = True
            retry_at = datetime.now(UTC) + timedelta(seconds=13)
            _json_response(request, 429, {"Retry-After": format_datetime(retry_at, usegmt=True)})
            return
        _json_response(request, 200, {})

    server = _ScriptedServer(responder)
    gateway = await _loopback_gateway(settings)
    try:
        result = await gateway.get(server.url, allowed_hosts=("127.0.0.1",))
    finally:
        await gateway.close()
        server.close()

    assert result.status_code == 200
    assert server.request_count == 2
    gap = server.request_times[1] - server.request_times[0]
    # The header date truncates to whole seconds, so the honored wait is >= 12s.
    assert gap >= 11.5


async def test_long_cooldown_returns_promptly_and_guards_same_host(
    settings, loopback_allowlist: None
) -> None:
    def responder(request: BaseHTTPRequestHandler) -> None:
        _json_response(request, 429, {"Retry-After": "900"})

    server = _ScriptedServer(responder)
    gateway = await _loopback_gateway(settings)
    try:
        started = time.monotonic()
        result = await gateway.get(server.url, allowed_hosts=("127.0.0.1",))
        elapsed = time.monotonic() - started

        assert result.status_code == 429
        assert result.header("retry-after") == "900"
        assert elapsed < 2.0
        assert server.request_count == 1

        with pytest.raises(UpstreamRateLimited) as exc:
            await gateway.get(server.url, allowed_hosts=("127.0.0.1",))
        retry_after = int(exc.value.headers["Retry-After"])
        assert 890 <= retry_after <= 900
        assert server.request_count == 1

        parallel = await asyncio.gather(
            *(gateway.get(server.url, allowed_hosts=("127.0.0.1",)) for _ in range(3)),
            return_exceptions=True,
        )
        assert all(isinstance(outcome, UpstreamRateLimited) for outcome in parallel)
        assert server.request_count == 1
    finally:
        await gateway.close()
        server.close()


async def test_cooldown_guard_is_isolated_per_host(settings) -> None:
    blocked_calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if (request.url.host or "") == "blocked.example":
            blocked_calls[0] += 1
            return httpx.Response(429, headers={"Retry-After": "900"})
        return httpx.Response(200, json={"ok": True})

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        blocked = await gateway.get(
            "https://blocked.example/feed", allowed_hosts=("blocked.example",)
        )
        assert blocked.status_code == 429
        assert blocked_calls[0] == 1

        with pytest.raises(UpstreamRateLimited):
            await gateway.get("https://blocked.example/feed", allowed_hosts=("blocked.example",))
        assert blocked_calls[0] == 1

        healthy = await gateway.get(
            "https://healthy.example/feed", allowed_hosts=("healthy.example",)
        )
        assert healthy.status_code == 200
    finally:
        await gateway.close()


async def test_long_503_cooldown_returns_promptly(settings) -> None:
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(503, headers={"Retry-After": "600"})

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await gateway.get(
            "https://api.example.org/feed", allowed_hosts=("api.example.org",)
        )
        assert result.status_code == 503
        assert calls[0] == 1
        with pytest.raises(UpstreamRateLimited):
            await gateway.get("https://api.example.org/feed", allowed_hosts=("api.example.org",))
        assert calls[0] == 1
    finally:
        await gateway.close()


async def test_unparseable_retry_after_falls_back_to_exponential(settings) -> None:
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(429, headers={"Retry-After": "soon-ish"})
        return httpx.Response(200, json={"ok": True})

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await gateway.get(
            "https://api.example.org/feed", allowed_hosts=("api.example.org",)
        )
        assert result.status_code == 200
        assert calls[0] == 2
    finally:
        await gateway.close()


async def test_not_found_is_never_retried(settings) -> None:
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(404, json={"error": "missing"})

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await gateway.get(
            "https://api.example.org/feed", allowed_hosts=("api.example.org",)
        )
        assert result.status_code == 404
        assert calls[0] == 1
    finally:
        await gateway.close()


def test_retry_after_parsing() -> None:
    parse = HttpGateway._retry_after_seconds
    assert parse("15") == 15.0
    assert parse(" 900 ") == 900.0
    future = datetime.now(UTC) + timedelta(minutes=15)
    parsed_future = parse(format_datetime(future, usegmt=True))
    assert parsed_future is not None and 890.0 <= parsed_future <= 900.0
    past = datetime.now(UTC) - timedelta(minutes=15)
    assert parse(format_datetime(past, usegmt=True)) == 0.0
    assert parse("soon") is None
    assert parse("") is None


async def test_one_attempt_is_enough_to_set_cooldown(settings):
    calls = 0

    async def busy(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        wait = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
        return httpx.Response(503, headers={"Retry-After": wait})

    settings.max_concurrency_per_host = 1
    http = HttpGateway(settings, transport=httpx.MockTransport(busy), resolve_dns=False)
    try:

        async def run() -> None:
            result = await http.post_json(
                "https://example.org/data", allowed_hosts=("example.org",), json_body={}
            )
            http_module.ensure_success(result, provider="example")

        errors = await asyncio.gather(run(), run(), return_exceptions=True)
        assert calls == 1
        assert all(110 <= int(err.headers["Retry-After"]) <= 120 for err in errors)
    finally:
        await http.close()
