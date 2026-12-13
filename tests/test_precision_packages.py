"""A registry identifier names one package; search hits that merely resemble it do not.

Fixtures are invented catalogs, so the selection rule is exercised without relying
on any real project.
"""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app


def _ask(settings, handler, question):  # type: ignore[no-untyped-def]
    settings.enable_ask = True
    transport = httpx.MockTransport(handler)
    with TestClient(create_app(settings, http_transport=transport, resolve_dns=False)) as api:
        response = api.post("/v1/ask", json={"question": question, "fresh": True})
        return response.raise_for_status().json()


def test_a_vendor_qualified_name_is_not_matched_by_another_vendors_package(settings):
    def handler(request: httpx.Request):
        assert request.url.host == "packagist.org"
        return httpx.Response(
            200,
            json={
                "total": 3,
                "results": [
                    {
                        "name": "acme/widgets",
                        "description": "Build widgets from plain arrays",
                        "downloads": 90,
                        "url": "https://example.invalid/acme-widgets",
                    },
                    {
                        "name": "zeta/widgets",
                        "description": "Extensions to `acme/widgets` for schemas",
                        "downloads": 40,
                        "url": "https://example.invalid/zeta-widgets",
                    },
                    {
                        "name": "other/widgets-bundle",
                        "description": "A bundle around acme/widgets",
                        "downloads": 5,
                        "url": "https://example.invalid/bundle",
                    },
                ],
            },
        )

    result = _ask(
        settings,
        handler,
        "What is the Packagist description of the PHP package acme/widgets?",
    )
    assert result["status"] == "complete"
    assert [row["key"] for row in result["rows"]] == ["acme/widgets"]
    summary = result["rows"][0]["fields"]["summary"]
    assert summary["value"] == "Build widgets from plain arrays"
    assert summary["confidence"] != "candidate"


def test_a_bare_name_shared_by_several_publishers_stays_unresolved(settings):
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            json={
                "total": 2,
                "results": [
                    {"name": "north/sprocket", "description": "Gears", "downloads": 3, "url": "u"},
                    {"name": "south/sprocket", "description": "Cogs", "downloads": 2, "url": "u"},
                ],
            },
        )

    result = _ask(
        settings, handler, "What is the Packagist description of the PHP package sprocket?"
    )
    assert result["status"] != "complete"
    assert len(result["rows"]) == 2


def test_the_nuget_identifier_a_request_names_is_the_package_reported(settings):
    def handler(request: httpx.Request):
        assert request.url.host == "azuresearch-usnc.nuget.org"
        return httpx.Response(
            200,
            json={
                "totalHits": 3,
                "data": [
                    {
                        "id": "Quillwork",
                        "description": "Quillwork handles retries, Hedging and Timeout limits.",
                        "projectUrl": "https://example.invalid/quillwork",
                        "tags": ["retry"],
                    },
                    {
                        "id": "Quillwork.Core",
                        "description": "Core of Quillwork with Hedging only.",
                        "projectUrl": "https://example.invalid/core",
                        "tags": [],
                    },
                    {
                        "id": "Contoso.Quillwork.Http",
                        "description": "HTTP helpers for Quillwork.",
                        "projectUrl": "https://example.invalid/http",
                        "tags": [],
                    },
                ],
            },
        )

    result = _ask(
        settings,
        handler,
        "Which strategies does the NuGet package Quillwork mention in its description?",
    )
    assert result["status"] == "complete"
    assert [row["key"] for row in result["rows"]] == ["Quillwork"]
    assert "Hedging" in str(result["rows"][0]["fields"]["summary"]["value"])


def test_a_nuget_identifier_match_does_not_override_a_brand_the_description_carries(settings):
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            json={
                "totalHits": 2,
                "data": [
                    {
                        "id": "Fernwood.NET",
                        "description": "Unrelated tooling",
                        "projectUrl": "https://example.invalid/a",
                        "tags": [],
                    },
                    {
                        "id": "Cedar.Net",
                        "description": "The official Fernwood.NET client",
                        "projectUrl": "https://example.invalid/b",
                        "tags": [],
                    },
                ],
            },
        )

    result = _ask(
        settings,
        handler,
        "The .NET JSON library branded 'Fernwood.NET' is implemented by which package, "
        "and what does its description say?",
    )
    assert [row["key"] for row in result["rows"]] == ["Cedar.Net"]
