from __future__ import annotations

import asyncio
import ssl
from types import SimpleNamespace

import httpx
import pytest
from curl_cffi.requests.exceptions import RequestException

from pergamon.errors import (
    NetworkRefused,
    UnsafeUpstreamURL,
    UpstreamError,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, _trust, ensure_allowed_url


def test_url_allowlist_rejects_scheme_host_and_private_targets() -> None:
    with pytest.raises(UnsafeUpstreamURL):
        ensure_allowed_url("http://api.crossref.org/works", ("api.crossref.org",))
    with pytest.raises(UnsafeUpstreamURL):
        ensure_allowed_url("https://example.com/works", ("api.crossref.org",))
    with pytest.raises(UnsafeUpstreamURL):
        ensure_allowed_url("https://user:pass@api.crossref.org/works", ("api.crossref.org",))
    # Wildcard hosts, opt-in HTTP, and opt-in nonstandard ports are supported.
    assert ensure_allowed_url("https://any.example.org/doc", ("*",)) == "https://any.example.org/doc"
    assert (
        ensure_allowed_url("http://legacy.example.org/doc", ("*",), allow_http=True)
        == "http://legacy.example.org/doc"
    )
    assert (
        ensure_allowed_url(
            "https://api.example.org:8443/v1", ("*",), allow_nonstandard_ports=True
        )
        == "https://api.example.org:8443/v1"
    )
    # Credentials remain rejected even with wildcard hosts.
    with pytest.raises(UnsafeUpstreamURL):
        ensure_allowed_url("https://user:pass@any.example.org/doc", ("*",), allow_http=True)


async def test_http_retries_transient_get_failures(settings) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    await http.close()

    assert result.status_code == 200
    assert result.json() == {"ok": True}
    assert calls == 2


async def test_http_enforces_response_size_limit(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 200_000)

    settings.max_response_bytes = 100_000
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamResponseTooLarge):
        await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    await http.close()


async def test_http_surfaces_network_failure_as_upstream_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamError):
        await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    await http.close()


async def test_a_proxy_that_refuses_a_host_is_named_and_not_retried(settings) -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        raise httpx.ProxyError("403 Forbidden", request=request)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(NetworkRefused, match=r"api\.crossref\.org") as caught:
        await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    assert sent == ["api.crossref.org"]
    assert caught.value.code == "network_refused" and not caught.value.retryable
    assert caught.value.details == {"host": "api.crossref.org", "publisher_reached": False}
    assert "says nothing about the record" in caught.value.message
    await http.close()


async def test_a_proxy_that_is_down_for_a_moment_is_asked_again(settings) -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(1)
        if len(sent) == 1:
            raise httpx.ProxyError("502 Bad Gateway", request=request)
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    assert len(sent) == 2
    await http.close()


async def test_a_browser_request_tells_a_proxy_fault_from_a_refusal(settings) -> None:
    class Browser:
        def __init__(self, status: int) -> None:
            self.status, self.calls = status, 0

        async def request(self, *_: object, **__: object) -> None:
            self.calls += 1
            raise RequestException(f"curl: (56) CONNECT tunnel failed, response {self.status}")

        async def close(self) -> None:
            return None

    http = HttpGateway(settings, resolve_dns=False)
    for status, refused in ((403, True), (502, False)):
        browser = Browser(status)
        http._browser = browser  # type: ignore[assignment]
        with pytest.raises(UpstreamError) as caught:
            await http.get(
                "https://api.crossref.org/", allowed_hosts=("api.crossref.org",), browser=True
            )
        assert isinstance(caught.value, NetworkRefused) is refused
        assert (browser.calls == 1) is refused
    await http.close()


async def test_http_does_not_advertise_brotli_without_decoder(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "br" not in request.headers.get("accept-encoding", "")
        return httpx.Response(200, json={"ok": True})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await http.get("https://api.crossref.org/works", allowed_hosts=("api.crossref.org",))
    await http.close()
    assert result.json() == {"ok": True}


async def test_http_does_not_retry_long_rate_limit_windows(settings) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "335"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await http.get(
        "https://api.crossref.org/works",
        allowed_hosts=("api.crossref.org",),
    )
    await http.close()
    assert result.status_code == 429
    assert calls == 1


async def test_truncated_catalog_response_retries_like_other_network_errors(settings):
    attempts = 0

    def interrupted(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.RemoteProtocolError("peer closed connection without a complete body")
        return httpx.Response(200, json={"results": []})

    http = HttpGateway(settings, transport=httpx.MockTransport(interrupted), resolve_dns=False)
    try:
        result = await http.get("https://example.org/catalog", allowed_hosts=("example.org",))
        assert attempts == 2 and result.json() == {"results": []}
    finally:
        await http.close()


async def test_musicbrainz_limits_parallel_starts_and_identifies_project(settings) -> None:
    import asyncio

    starts: list[float] = []
    settings.min_host_interval_seconds = 0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "musicbrainz.org":
            starts.append(asyncio.get_running_loop().time())
            assert "github.com/MarkLernReBar/pergamon" in request.headers["user-agent"]
        else:
            assert request.headers["user-agent"] == settings.user_agent_header
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        await asyncio.gather(
            *(
                http.get(f"https://{host}/", allowed_hosts=(host,))
                for host in ("musicbrainz.org", "api.crossref.org", "musicbrainz.org")
            )
        )
    finally:
        await http.close()
    assert len(starts) == 2
    assert starts[1] - starts[0] >= 1.0


async def test_wikimedia_editions_share_project_identity_spacing_and_cooldown(settings):
    import asyncio

    from pergamon.errors import UpstreamRateLimited

    starts = []

    def handle(request):
        starts.append(asyncio.get_running_loop().time())
        assert "github.com/MarkLernReBar/pergamon" in request.headers["user-agent"]
        assert "From" not in request.headers
        if request.url.host == "www.wikidata.org":
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=httpx.MockTransport(handle), resolve_dns=False)
    try:
        hosts = ("*.wikipedia.org", "www.wikidata.org")
        await http.get("https://en.wikipedia.org/w/api.php", allowed_hosts=hosts)
        result = await http.get("https://www.wikidata.org/w/api.php", allowed_hosts=hosts)
        assert result.status_code == 429
        with pytest.raises(UpstreamRateLimited):
            await http.get("https://de.wikipedia.org/w/api.php", allowed_hosts=hosts)
        assert len(starts) == 2 and starts[1] - starts[0] >= 0.30
    finally:
        await http.close()


async def test_every_sec_request_names_the_tool_and_the_contact(settings):
    settings.contact_email = "data@example.org"
    seen = {}

    def handle(request):
        seen[request.url.host] = request.headers.get_list("user-agent")
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=httpx.MockTransport(handle), resolve_dns=False)
    hosts = ("www.sec.gov", "data.sec.gov", "efts.sec.gov", "adviserinfo.sec.gov", "example.org")
    try:
        for host in hosts:
            # A header of the provider cannot hide who is asking.
            await http.get(f"https://{host}/", allowed_hosts=hosts, headers={"user-agent": "Mine"})
    finally:
        await http.close()
    named = [f"{settings.user_agent_header} data@example.org"]
    assert seen == {**dict.fromkeys(hosts[:4], named), "example.org": ["Mine"]}


async def test_sec_rate_block_pauses_every_sec_host(settings):
    from pergamon.errors import UpstreamRateLimited, UpstreamRejected
    from pergamon.http import ensure_success

    asked = []

    def handle(request):
        asked.append(request.url.host)
        page = "<h1>Your Request Originates from an Undeclared Automated Tool</h1>"
        if request.url.host != "www.sec.gov":
            page = "<h1>SEC.gov | Request Rate Threshold Exceeded</h1>"
        return httpx.Response(403, text=page)

    http = HttpGateway(settings, transport=httpx.MockTransport(handle), resolve_dns=False)
    hosts = ("www.sec.gov", "data.sec.gov", "efts.sec.gov")
    try:
        refused = await http.get("https://www.sec.gov/", allowed_hosts=hosts)
        with pytest.raises(UpstreamRejected, match="PERGAMON_CONTACT_EMAIL"):
            ensure_success(refused, provider="sec")
        blocked = await http.get("https://data.sec.gov/", allowed_hosts=hosts)
        with pytest.raises(UpstreamRateLimited, match="ten minutes.*or use another network") as err:
            ensure_success(blocked, provider="sec")
        assert err.value.headers["Retry-After"] == "600"
        # The three hosts share the limit, so none of them is asked again.
        with pytest.raises(UpstreamRateLimited, match="Request Rate Threshold Exceeded"):
            await http.get("https://efts.sec.gov/", allowed_hosts=hosts)
        # The adviser site is run apart, and a block there covers its own hosts.
        advisers = ("adviserinfo.sec.gov", "reports.adviserinfo.sec.gov")
        await http.get("https://reports.adviserinfo.sec.gov/", allowed_hosts=advisers)
        with pytest.raises(UpstreamRateLimited, match="Request Rate Threshold Exceeded"):
            await http.get("https://adviserinfo.sec.gov/", allowed_hosts=advisers)
    finally:
        await http.close()
    assert asked == ["www.sec.gov", "data.sec.gov", "reports.adviserinfo.sec.gov"]


async def test_a_failed_tunnel_gives_its_place_back(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\nno TLS here")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{port}")
    for name in ("ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    http = HttpGateway(settings, resolve_dns=False)
    for _ in range(3):
        with pytest.raises(httpx.ConnectError):
            await http._request_once(
                "GET",
                "https://broken.example/",
                params=None,
                headers=None,
                json_body=None,
                form_body=None,
                allowed_hosts=("broken.example",),
            )
    pools = [t._pool for t in http._client._mounts.values() if t is not None]
    assert pools and not any(pool.connections for pool in pools)
    await http.close()
    server.close()


async def test_two_requests_can_give_back_failed_tunnels_at_once(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    connections: list[object] = []

    class Tunnel:
        _connected = False

        async def aclose(self) -> None:
            connections.clear()  # The other request is done first.

    connections.extend([Tunnel(), Tunnel()])
    pool = SimpleNamespace(_connections=connections, _requests=[])
    transport = SimpleNamespace(_pool=pool, aclose=http._client._transport.aclose)
    http._client._transport = transport  # type: ignore[assignment]
    await http._drop_failed_tunnels()
    assert connections == []
    await http.close()


def test_added_intermediates_keep_the_checks_on() -> None:
    context = _trust()
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname
    # The added certificate is no end of a chain, also on Python 3.13.
    assert not context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
    names = [dict(part[0] for part in one["subject"]) for one in context.get_ca_certs()]
    assert "Entrust OV TLS Issuing RSA CA 2" in {name.get("commonName") for name in names}
