from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.families import FeedAdapter
from pergamon.research import Evidence

UV_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>PyPI recent updates for uv</title>
    <link>https://pypi.org/project/uv/</link>
    <description>Recent updates to the Python Package Index for uv</description>
    <language>en</language>
    <item>
      <title>0.13.15</title>
      <link>https://pypi.org/project/uv/0.13.15/</link>
      <description>An extremely fast Python package and project manager.</description>
      <author>publisher@example.org</author>
      <pubDate>Sat, 12 Dec 2026 10:33:29 GMT</pubDate>
    </item>
    <item>
      <title>0.14.0rc1</title>
      <link>https://pypi.org/project/uv/0.14.0rc1/</link>
      <description>An extremely fast Python package and project manager.</description>
      <author>publisher@example.org</author>
      <pubDate>Thu, 10 Dec 2026 14:47:38 GMT</pubDate>
    </item>
    <item>
      <title>0.13.14</title>
      <link>https://pypi.org/project/uv/0.13.14/</link>
      <description>An extremely fast Python package and project manager.</description>
      <author>publisher@example.org</author>
      <pubDate>Fri, 04 Dec 2026 15:13:15 GMT</pubDate>
    </item>
  </channel>
</rss>"""


async def _call(settings, handler, options):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(FeedAdapter(settings, http), "pypi.releases", options)
    finally:
        await http.close()


async def test_pypi_releases_keep_feed_order_and_drop_author_email(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, content=UV_FEED)

    result = await _call(settings, handler, {"project": "uv", "limit": 2})
    assert [str(url) for url in seen] == ["https://pypi.org/rss/project/uv/releases.xml"]
    assert [r["version"] for r in result.data["releases"]] == ["0.13.15", "0.14.0rc1"]
    assert result.data["count"] == 2
    assert result.page is not None and result.page.total == 3
    assert "prereleases" in result.data["scope"]
    first = result.primitives[0]
    assert first.kind == "document"
    assert first.identifiers == {"project": "uv", "version": "0.13.15", "release": "uv/0.13.15"}
    assert first.url == "https://pypi.org/project/uv/0.13.15/"
    assert first.published_at is not None and first.published_at.isoformat().startswith(
        "2026-12-12T10:33:29"
    )
    dumped = result.model_dump_json()
    assert "publisher@example.org" not in dumped
    assert "extremely fast" not in dumped


async def test_pypi_releases_normalizes_project_name_in_url(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rss/project/zope-interface/releases.xml"
        return httpx.Response(200, content=UV_FEED.replace(b"/uv/", b"/zope-interface/"))

    result = await _call(settings, handler, {"project": "Zope.Interface"})
    assert result.data["project"] == "zope-interface"
    assert result.primitives[0].identifiers["project"] == "zope-interface"


@pytest.mark.parametrize("project", ["", "-uv", "uv-", "a/b", "uv?x=1", "uv%2f", "a b", "x" * 101])
def test_pypi_releases_rejects_invalid_project_names(settings, project: str) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    model = FeedAdapter(settings, http).capability("pypi.releases").input_model
    with pytest.raises(ValidationError):
        model.model_validate({"project": project})


@pytest.mark.parametrize("limit", [0, 101])
def test_pypi_releases_limit_bounds(settings, limit: int) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    model = FeedAdapter(settings, http).capability("pypi.releases").input_model
    with pytest.raises(ValidationError):
        model.model_validate({"project": "uv", "limit": limit})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda x: x.replace(b"<title>0.14.0rc1</title>", b"<title></title>"),
        lambda x: x.replace(b"Thu, 10 Dec 2026 14:47:38 GMT", b"not a date"),
        lambda x: x.replace(b"https://pypi.org/project/uv/0.14.0rc1/", b"https://evil.test/x/"),
        lambda x: x.replace(b"</channel>", b""),
        lambda x: x.replace(b"<rss", b"<feed"),
    ],
)
async def test_pypi_releases_surfaces_malformed_feed(settings, mutate) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=mutate(UV_FEED))

    with pytest.raises(UpstreamError):
        await _call(settings, handler, {"project": "uv"})


async def test_pypi_releases_unknown_project_is_rejected_not_empty(settings) -> None:
    with pytest.raises(UpstreamRejected):
        await _call(settings, lambda request: httpx.Response(404), {"project": "no-such-project"})


def test_feed_links_directly_to_the_version_without_loading_history(settings: Settings) -> None:
    def publisher(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rss/project/uv/releases.xml":
            return httpx.Response(200, content=UV_FEED)
        assert request.url.path == "/pypi/uv/0.14.0rc1/json"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "uv",
                    "version": "0.14.0rc1",
                    "release_url": "https://pypi.org/project/uv/0.14.0rc1/",
                    "requires_python": ">=3.8",
                    "yanked": False,
                },
                "urls": [],
            },
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:
        feed = {
            "provider": "feeds",
            "capability": "pypi.releases",
            "options": {"project": "uv", "limit": 2},
        }
        response = client.post("/v1/records", json={"calls": [feed]})
        (source,) = Evidence.model_validate_json(response.raise_for_status().content).sources
        assert source.limitations and "prereleases" in source.limitations
        call = source.records[1].detail
        assert call and call.provider == "pypi" and call.capability == "releases.get"
        assert call.options == {"project": "uv", "version": "0.14.0rc1"}
        response = client.post(
            "/v1/records",
            json={
                "calls": [
                    call.model_dump(mode="json", include={"provider", "capability", "options"})
                ]
            },
        )
        (source,) = Evidence.model_validate_json(response.raise_for_status().content).sources
        (release,) = source.records
        assert release.title == "uv 0.14.0rc1"
        assert release.facts["version"] == "0.14.0rc1" and release.facts["yanked"] is False
        assert release.facts["requires_python"] == ">=3.8"
