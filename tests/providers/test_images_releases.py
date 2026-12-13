from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.errors import PrimitiveMappingError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.manifest import DeclarativeAdapter, load_manifests
from pergamon.research import Evidence, RecordCall


def test_image_pages_preserve_credits_and_search_filters(settings: Settings) -> None:
    calls: list[str] = []

    def publisher(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.openverse.org"
        assert request.url.path == "/v1/images/"
        page = len(calls) + 1
        assert dict(request.url.params) == {
            "q": "redwood forest",
            "license": "by",
            "category": "photograph",
            "page": str(page),
            "page_size": "1",
        }
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "result_count": 2,
                "page_count": 2,
                "page": page,
                "page_size": 1,
                "results": [
                    {
                        "id": f"photo-{page}",
                        "title": f"Redwoods {page}",
                        "foreign_landing_url": f"https://example.org/art/{page}",
                        "url": f"https://example.org/{page}.jpg",
                        "creator": "A. Artist",
                        "attribution": f"Redwoods {page} by A. Artist, CC BY 4.0",
                        "license": "by",
                        "license_version": "4.0",
                        "license_url": "https://creativecommons.org/licenses/by/4.0/",
                    }
                ],
            },
        )

    call = RecordCall(
        provider="openverse",
        capability="images.search",
        options={
            "query": "redwood forest",
            "category": "photograph",
            "license": "by",
            "page_size": 1,
        },
    )
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:
        for page in (1, 2):
            response = client.post("/v1/records", json={"calls": [call.model_dump(mode="json")]})
            evidence = Evidence.model_validate_json(response.raise_for_status().content)
            assert evidence.status == "complete"
            (source,) = evidence.sources
            assert source.provenance and source.provenance.source_urls == [calls[-1]]
            assert source.page and source.page.total == 2
            (image,) = source.records
            assert image.id == f"photo-{page}"
            assert image.url == f"https://example.org/art/{page}"
            assert image.facts["image_url"] == f"https://example.org/{page}.jpg"
            assert image.facts["authors"] == ["A. Artist"]
            assert image.facts["license"] == "by"
            assert image.facts["license_url"] == "https://creativecommons.org/licenses/by/4.0/"
            assert image.facts["attribution"] == f"Redwoods {page} by A. Artist, CC BY 4.0"
            if page == 1:
                (call,) = evidence.next_calls
            else:
                assert not evidence.next_calls
    assert len(calls) == 2


async def test_missing_page_count_does_not_imply_the_end(settings: Settings) -> None:
    def publisher(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"page": 1, "result_count": 3, "results": []})

    http = HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)
    adapter = DeclarativeAdapter(next(m for m in load_manifests() if m.id == "openverse"), http)
    try:
        with pytest.raises(ValidationError):
            await call_adapter(adapter, "images.search", {"query": "orchard", "page": 0})
        with pytest.raises(PrimitiveMappingError, match="page"):
            await call_adapter(adapter, "images.search", {"query": "orchard"})
    finally:
        await http.close()


async def test_release_notes_use_tag_and_publication_date(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERGAMON_GITHUB_TOKEN", raising=False)
    endpoint = "https://api.github.com/repos/astral-sh/uv/releases/latest"

    def publisher(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        if request.url.path == "/repos/sample/library/releases/latest":
            return httpx.Response(404, json={"message": "Not Found"})
        assert str(request.url) == endpoint
        return httpx.Response(
            200,
            json={
                "id": 479380592,
                "tag_name": "0.13.15",
                "name": None,
                "created_at": "2026-12-11T08:00:00Z",
                "published_at": "2026-12-12T10:36:16Z",
                "body": "## Notes\nA new build.",
                "html_url": "https://github.com/astral-sh/uv/releases/tag/0.13.15",
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)
    adapter = DeclarativeAdapter(next(m for m in load_manifests() if m.id == "github"), http)
    try:
        result = await call_adapter(
            adapter, "releases.latest", {"owner": "astral-sh", "repo": "uv"}
        )
        assert result.source_urls == [endpoint]
        (release,) = result.primitives
        assert release.kind == "document" and release.id == "479380592"
        assert release.title == "0.13.15" and release.content == "## Notes\nA new build."
        assert release.published_at and release.published_at.day == 12
        assert release.url == "https://github.com/astral-sh/uv/releases/tag/0.13.15"
        with pytest.raises(ValidationError):
            await call_adapter(adapter, "releases.latest", {"owner": "sample", "repo": "a/b"})
        with pytest.raises(UpstreamRejected, match="404"):
            await call_adapter(adapter, "releases.latest", {"owner": "sample", "repo": "library"})
    finally:
        await http.close()
