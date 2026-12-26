from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.version_docs import PythonDocsOptions, VersionDocsAdapter, build_adapters

DATE = "Sun, 13 Dec 2026 16:07:02 GMT"

PROJECT = {
    "slug": "requests",
    "name": "requests",
    "language": {"code": "en", "name": "English"},
    "programming_language": {"code": "py", "name": "Python"},
    "default_version": "latest",
    "repository": {"type": "git", "url": "https://github.com/requests/requests.git"},
}


def _version(slug: str, *, active: bool = True, built: bool = True, privacy: str = "public"):
    return {
        "slug": slug,
        "active": active,
        "built": built,
        "type": "tag",
        "identifier": "1108058626450b863d154bb74d669754b480caa4",
        "privacy_level": privacy,
        "hidden": False,
        "urls": {
            "documentation": f"https://requests.readthedocs.io/en/{slug}/",
            "vcs": f"https://github.com/requests/requests/tree/{slug}/",
        },
    }


def _adapter(settings, handler) -> tuple[VersionDocsAdapter, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return VersionDocsAdapter(http), http


def _rtd_handler(versions: dict[str, dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"date": DATE}
        if request.url.host == "requests.readthedocs.io":
            assert request.url.path == "/en/v2.9.1/"
            return httpx.Response(
                200,
                headers=headers,
                text="<html><title>Requests: HTTP for Humans &#8212; Requests 2.9.1 "
                "documentation</title></html>",
            )
        assert request.url.host == "readthedocs.org"
        if request.url.path == "/api/v3/projects/requests/":
            return httpx.Response(200, json=PROJECT, headers=headers)
        if request.url.path == "/api/v3/projects/requests/versions/":
            slug = request.url.params.get("slug")
            if slug is None:
                return httpx.Response(
                    200,
                    headers=headers,
                    json={
                        "count": 16,
                        "next": "https://readthedocs.org/api/v3/projects/requests/versions/?offset=2",
                        "results": [_version("latest"), _version("v2.9.1")],
                    },
                )
            found = [versions[slug]] if slug in versions else []
            return httpx.Response(
                200, json={"count": len(found), "results": found}, headers=headers
            )
        return httpx.Response(404, json={"detail": "No Project matches the given query."})

    return handler


async def test_build_adapters_exposes_primitives_for_every_capability(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    (adapter,) = build_adapters(http)
    await http.close()
    assert adapter.provider_id == "version-docs"
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}


async def test_resolve_prefixes_version_and_reports_verified_fields(settings) -> None:
    adapter, http = _adapter(settings, _rtd_handler({"v2.9.1": _version("v2.9.1")}))
    result = await call_adapter(
        adapter, "readthedocs.resolve", {"project": "requests", "version": "2.9.1"}
    )
    await http.close()

    doc = result.data["documentation"]
    assert doc["requested_version"] == "2.9.1"
    assert doc["version"] == "v2.9.1"
    assert doc["documentation_url"] == "https://requests.readthedocs.io/en/v2.9.1/"
    assert doc["commit_or_ref"] == "1108058626450b863d154bb74d669754b480caa4"
    assert doc["source_repository"] == "https://github.com/requests/requests.git"
    assert doc["programming_language"] == "py"
    assert doc["page_title"] == "Requests: HTTP for Humans — Requests 2.9.1 documentation"
    assert doc["evidence"]["retrieved_at"] == "2026-12-13T16:07:02+00:00"
    assert doc["evidence"]["checks"]["built"] is True
    assert result.source_urls[-1] == "https://requests.readthedocs.io/en/v2.9.1/"
    (primitive,) = result.primitives
    assert primitive.kind == "document"
    assert primitive.identifiers == {"readthedocs_project": "requests", "version": "v2.9.1"}


@pytest.mark.parametrize("flag", ["active", "built", "privacy"])
async def test_resolve_refuses_versions_that_are_not_published(settings, flag) -> None:
    unpublished = {
        "v2.31.0": _version(
            "v2.31.0",
            active=flag != "active",
            built=flag != "built",
            privacy="private" if flag == "privacy" else "public",
        )
    }
    adapter, http = _adapter(settings, _rtd_handler(unpublished))
    with pytest.raises(ResourceNotFound, match="not built or public"):
        await call_adapter(
            adapter, "readthedocs.resolve", {"project": "requests", "version": "2.31.0"}
        )
    await http.close()


async def test_resolve_unknown_version_and_project(settings) -> None:
    adapter, http = _adapter(settings, _rtd_handler({}))
    with pytest.raises(ResourceNotFound, match="readthedocs.versions"):
        await call_adapter(
            adapter, "readthedocs.resolve", {"project": "requests", "version": "9.9.9"}
        )
    with pytest.raises(ResourceNotFound, match="project not found"):
        await call_adapter(adapter, "readthedocs.resolve", {"project": "nope", "version": "1"})
    await http.close()


async def test_resolve_rejects_foreign_documentation_host(settings) -> None:
    version = _version("latest")
    version["urls"]["documentation"] = "https://evil.example.com/en/latest/"  # type: ignore[index]
    adapter, http = _adapter(settings, _rtd_handler({"latest": version}))
    with pytest.raises(Exception, match="Unexpected Read the Docs documentation host"):
        await call_adapter(
            adapter, "readthedocs.resolve", {"project": "requests", "version": "latest"}
        )
    await http.close()


async def test_resolve_surfaces_upstream_rate_limit(settings) -> None:
    adapter, http = _adapter(
        settings, lambda request: httpx.Response(429, headers={"retry-after": "7"})
    )
    with pytest.raises(UpstreamRateLimited):
        await call_adapter(
            adapter, "readthedocs.resolve", {"project": "requests", "version": "latest"}
        )
    await http.close()


async def test_versions_lists_published_releases_with_next_offset(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/versions/"):
            seen.append(request.url)
        return _rtd_handler({})(request)

    adapter, http = _adapter(settings, handler)
    result = await call_adapter(
        adapter, "readthedocs.versions", {"project": "requests", "limit": 2}
    )
    await http.close()

    assert seen[0].params["active"] == "true"
    assert seen[0].params["built"] == "true"
    assert seen[0].params["limit"] == "2"
    assert [v["version"] for v in result.data["versions"]] == ["latest", "v2.9.1"]
    assert result.data["evidence"]["retrieved_at"] == "2026-12-13T16:07:02+00:00"
    assert result.page is not None and result.page.next_cursor == "2"
    assert len(result.primitives) == 2


def test_inputs_reject_arbitrary_urls_and_traversal() -> None:
    from pydantic import ValidationError

    adapter = VersionDocsAdapter.__new__(VersionDocsAdapter)
    model = adapter.describe().capabilities[0].input_model
    for bad in ("../x", "https://evil.example.com", "a/b", ""):
        with pytest.raises(ValidationError):
            model.model_validate({"project": "requests", "version": bad})
    with pytest.raises(ValidationError):
        model.model_validate({"project": "requests/../x", "version": "1"})
    for bad in ("2.7", "3.12/../x", "latest"):
        with pytest.raises(ValidationError):
            PythonDocsOptions.model_validate({"version": bad})
    with pytest.raises(ValidationError):
        PythonDocsOptions.model_validate({"version": "3.12", "module": "../secret"})


PY_PAGE = (
    "<html><head><title>json &#8212; JSON encoder and decoder &#8212; "
    "Python 3.12.16 documentation</title></head><body>"
    "Last updated on Dec 09, 2026 (14:32 UTC).</body></html>"
)


async def test_python_module_page_is_verified_and_dated(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "docs.python.org"
        assert request.url.path == "/3.12/library/json.html"
        return httpx.Response(
            200,
            text=PY_PAGE,
            headers={"date": DATE, "last-modified": "Wed, 09 Dec 2026 14:34:15 GMT"},
        )

    adapter, http = _adapter(settings, handler)
    result = await call_adapter(adapter, "python.resolve", {"version": "3.12", "module": "json"})
    await http.close()

    doc = result.data["documentation"]
    assert doc["release"] == "3.12.16"
    assert doc["documentation_url"] == "https://docs.python.org/3.12/library/json.html"
    assert doc["evidence"]["last_modified"] == "2026-12-09T14:34:15+00:00"
    assert doc["evidence"]["page_last_updated"] == "Dec 09, 2026 (14:32 UTC)"
    assert doc["evidence"]["retrieved_at"] == "2026-12-13T16:07:02+00:00"
    (primitive,) = result.primitives
    assert primitive.updated_at is not None and primitive.updated_at.year == 2026


async def test_python_index_title_and_missing_release(settings) -> None:
    pages = {
        "/3.12/": "<title>3.12.16 Documentation</title>",
        "/3.99/": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = pages[request.url.path]
        if body is None:
            return httpx.Response(404, text="<title>404 Not Found</title>")
        return httpx.Response(200, text=body, headers={"date": DATE})

    adapter, http = _adapter(settings, handler)
    result = await call_adapter(adapter, "python.resolve", {"version": "3.12"})
    assert result.data["documentation"]["release"] == "3.12.16"
    assert result.data["documentation"]["evidence"]["last_modified"] is None
    with pytest.raises(ResourceNotFound, match="3.99"):
        await call_adapter(adapter, "python.resolve", {"version": "3.99"})
    await http.close()


async def test_a_version_without_its_state_is_an_error(settings) -> None:
    changed = _version("latest")
    del changed["privacy_level"]
    adapter, http = _adapter(settings, _rtd_handler({"latest": changed}))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(
            adapter, "readthedocs.resolve", {"project": "requests", "version": "latest"}
        )
    await http.close()


async def test_versions_that_cannot_be_read_are_not_left_out_in_silence(settings) -> None:
    unread = {"name": "v1", "privacy_level": "public"}
    private = _version("secret", privacy="private")

    def handler(rows):
        return lambda _: httpx.Response(200, json={"count": len(rows), "results": rows})

    async def ask(rows):
        adapter, http = _adapter(settings, handler(rows))
        try:
            return await call_adapter(adapter, "readthedocs.versions", {"project": "requests"})
        finally:
            await http.close()

    for rows in ([], [private]):
        result = await ask(rows)
        assert result.data["versions"] == [] and "note" not in result.data
    result = await ask([_version("latest"), unread, private])
    assert len(result.data["versions"]) == 1 and "1 of 2 rows" in result.data["note"]
    with pytest.raises(UpstreamError):
        await ask([unread])
