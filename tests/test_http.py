from __future__ import annotations

import httpx
import pytest

from pergamon.errors import UnsafeUpstreamURL, UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway, ensure_allowed_url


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
