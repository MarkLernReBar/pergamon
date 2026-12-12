"""Wordy requests for one software project are read against registry publications.

The clue is a described job, not a name: the registry supplies candidates, and the
project's own description, labels and download activity decide which one the
question is asking about.  Fixtures here are invented catalogs, so the selection
rule is exercised without relying on any real project.
"""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.packages import _seen, interpret


def test_longer_form_of_a_request_word_counts_as_the_same_evidence():
    assert _seen("async", {"asynchronous"})
    assert _seen("serialisation", {"serialisations"})
    assert not _seen("data", {"database"})
    assert not _seen("map", {"mapper"})


def test_described_job_becomes_a_registry_topic_search():
    clue = interpret(
        "Our new Rust daemon loads and saves its state in several file formats, and we want "
        "the de-facto standard crate for that work rather than a specialised one. "
        "What does its own description say?"
    )
    assert clue is not None
    assert clue.registry == "crates" and clue.standard and clue.broad
    assert clue.calls[0].provider == "crates"
    assert clue.calls[0].options["sort"] == "downloads"
    assert "serializ" in str(clue.calls[0].options["query"])


def test_capability_words_are_never_taken_as_a_project_name():
    clue = interpret(
        "For a new Rust tool, which crate is the community default for parsing flags, "
        "options and subcommands, and what kind of parser does its listing call it?"
    )
    assert clue is not None
    query = str(clue.calls[0].options["query"])
    assert "command line argument parser" == query
    assert "default" not in query and "community" not in query


def test_questions_that_name_a_project_keep_their_exact_lookup():
    assert interpret("What does the npm package 'pixel-grid' publish as its description?") is None
    assert interpret("Which Ruby gem is the HTML parser 'leaflet', and what does it say?") is None
    assert interpret("Show me the crates.io record for dome, including its summary.") is None


def test_irrelevant_or_out_of_scope_requests_stay_out_of_the_registry():
    assert interpret("How many weekly downloads does the Node.js library have in total?") is None
    assert interpret("Which Rust crate detects malware families in firmware images?") is None
    assert interpret("Which Ruby gem is explained in the attached specification?") is None


def test_topic_phrasing_from_the_earlier_clue_contract_is_unchanged():
    clue = interpret(
        "For application telemetry, PHP projects typically adopt one package. "
        "What description does its record give?"
    )
    assert clue is not None
    assert clue.registry == "packagist" and clue.anchor is None
    assert clue.calls[0].options == {"query": "telemetry", "limit": 10}


def _app(settings, handler):  # type: ignore[no-untyped-def]
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> dict[str, object]:
    return api.post("/v1/ask", json={"question": question, "fresh": True}).raise_for_status().json()


def test_general_purpose_request_outranks_a_wider_downloaded_specialist(settings):
    settings.enable_ask = True
    seen: list[str] = []

    def handler(request: httpx.Request):
        seen.append(request.url.host)
        assert request.url.host == "crates.io"
        assert request.url.params["sort"] == "downloads"
        return httpx.Response(
            200,
            json={
                "crates": [
                    {
                        "name": "waveform",
                        "id": "waveform",
                        "description": "A JSON serialization file format",
                        "downloads": 900_000,
                        "homepage": "https://example.invalid/waveform",
                    },
                    {
                        "name": "bridget",
                        "id": "bridget",
                        "description": "A generic serialization/deserialization framework",
                        "downloads": 400_000,
                        "homepage": "https://example.invalid/bridget",
                    },
                    {
                        "name": "bridget-derive",
                        "id": "bridget-derive",
                        "description": "Macros for bridget",
                        "downloads": 1_000,
                    },
                    {
                        "name": "bramble",
                        "id": "bramble",
                        "description": "A feed reader for podcasts",
                        "downloads": 1_200_000,
                    },
                ],
                "meta": {"total": 4},
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "We are writing a Rust service that reads and writes several data formats and "
            "want the de-facto standard crate for this work, not a specialised one. "
            "What does its own one-line description say it provides?",
        )
    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "bridget"
    assert row["fields"]["summary"]["value"] == "A generic serialization/deserialization framework"
    assert row["fields"]["url"]["value"] == "https://example.invalid/bridget"
    source = result["sources"][0]
    assert source["provenance"]["attribution"] == "crates.io"
    assert seen == ["crates.io"]


def test_general_purpose_logger_is_not_a_single_format_or_transport_addon(settings):
    settings.enable_ask = True

    def handler(request: httpx.Request):
        assert request.url.host == "registry.npmjs.org"
        return httpx.Response(
            200,
            json={
                "objects": [
                    {
                        "package": {
                            "name": "loggy",
                            "description": "JSON logger for Node.js and browser.",
                            "links": {"npm": "https://example.invalid/loggy"},
                            "keywords": ["log", "logger", "json"],
                        },
                        "downloads": {"monthly": 900_000, "weekly": 200_000},
                    },
                    {
                        "package": {
                            "name": "rolly",
                            "description": "A logger for just about everything.",
                            "links": {"npm": "https://example.invalid/rolly"},
                            "keywords": ["logger", "logging", "logs"],
                        },
                        "downloads": {"monthly": 400_000, "weekly": 90_000},
                    },
                    {
                        "package": {
                            "name": "rolly-sink",
                            "description": "A logger transport for rolly that writes to one host.",
                            "links": {"npm": "https://example.invalid/rolly-sink"},
                            "keywords": ["logger", "transport"],
                        },
                        "downloads": {"monthly": 50_000, "weekly": 12_000},
                    },
                    {
                        "package": {
                            "name": "shiny",
                            "description": "A tiny component kit.",
                            "links": {"npm": "https://example.invalid/shiny"},
                            "keywords": ["ui"],
                        },
                        "downloads": {"monthly": 5_000_000, "weekly": 1_000_000},
                    },
                ],
                "total": 4,
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "A Node.js service needs a general-purpose logger rather than a single-transport "
            "one. Which long-established package should the team reach for, and how does its "
            "listing summarise what it logs?",
        )
    assert result["status"] == "complete"
    assert result["rows"][0]["key"] == "rolly"
    assert result["rows"][0]["fields"]["summary"]["value"] == "A logger for just about everything."


def test_the_named_variant_a_request_insists_on_is_the_one_reported(settings):
    settings.enable_ask = True

    def handler(request: httpx.Request):
        assert request.url.host == "azuresearch-usnc.nuget.org"
        assert request.url.params["q"] == "swagger"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "Quills.OpenApi.Base",
                        "description": "Swagger tools for documenting an HTTP API.",
                        "projectUrl": "https://example.invalid/base",
                        "tags": ["swagger"],
                    },
                    {
                        "id": "Quills.OpenApi.Redoc",
                        "description": "Swagger generator component that renders Redoc.",
                        "projectUrl": "https://example.invalid/redoc",
                        "tags": ["swagger"],
                    },
                    {
                        "id": "Quills.OpenApi.Newtonsoft",
                        "description": "Swagger generator opt-in component to support newtonsoft "
                        "serializer behaviours.",
                        "projectUrl": "https://example.invalid/newtonsoft",
                        "tags": ["swagger"],
                    },
                ],
                "totalHits": 3,
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "An ASP.NET Core project builds OpenAPI documents and needs the add-on that makes "
            "the Swagger generator respect Newtonsoft serialisation behaviour. Which package is "
            "it, and what does its summary say it opts into?",
        )
    assert result["status"] == "complete"
    assert result["rows"][0]["key"] == "Quills.OpenApi.Newtonsoft"
    assert "opt-in" in str(result["rows"][0]["fields"]["summary"]["value"])


def test_equivalent_registry_offers_are_reported_as_unresolved(settings):
    settings.enable_ask = True

    def handler(request: httpx.Request):
        assert request.url.host == "packagist.org"
        return httpx.Response(
            200,
            json={
                "total": 2,
                "results": [
                    {
                        "name": "north/logbook",
                        "description": "Sends your logs to files and sockets",
                        "downloads": 700,
                        "url": "https://example.invalid/logbook",
                    },
                    {
                        "name": "south/logbook",
                        "description": "Sends your logs to files and sockets",
                        "downloads": 700,
                        "url": "https://example.invalid/logbook-copy",
                    },
                ],
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "In PHP, which logging library sends records to files and sockets according to its "
            "own description? Give the vendor/name identifier and its summary.",
        )
    assert result["status"] != "complete"
    assert not result["rows"]
    assert any("does not single one out" in note for note in result["coverage"]["limitations"])


def test_a_project_index_without_topic_search_uses_a_published_reference(settings):
    settings.enable_ask = True
    requested = []

    def handler(request: httpx.Request):
        if request.url.host == "en.wikipedia.org":
            assert "Puffin" not in str(request.url.params["gsrsearch"])
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "pageid": 1,
                                "title": "HTTP cookie",
                                "extract": "A cookie is a small piece of data for a browser.",
                                "fullurl": "https://en.wikipedia.org/wiki/HTTP_cookie",
                            },
                            {
                                "pageid": 3,
                                "title": "Toucan",
                                "extract": "Toucan is a long-standing C++ HTTP client library "
                                "with a short friendly tagline about talking to web services.",
                                "fullurl": "https://en.wikipedia.org/wiki/Toucan",
                            },
                            {
                                "pageid": 2,
                                "title": "Puffin (software)",
                                "extract": "Puffin is an HTTP client library for the Python "
                                "programming language. It aims at a small, readable API.",
                                "fullurl": "https://en.wikipedia.org/wiki/Puffin_(software)",
                            },
                        ],
                        "searchinfo": {"totalhits": 3},
                    }
                },
            )
        assert request.url.host == "pypi.org"
        requested.append(request.url.path)
        assert request.url.path == "/pypi/puffin/json"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "Puffin",
                    "summary": "Talking to web services, pleasantly",
                    "home_page": "https://example.invalid/puffin",
                }
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "In Python, which library is the long-standing HTTP client whose summary is a short "
            "friendly tagline about talking to web services? Give the project name and that "
            "tagline.",
        )
    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "Puffin"
    assert row["fields"]["summary"]["value"] == "Talking to web services, pleasantly"
    assert row["fields"]["reference_title"]["value"] == "Puffin (software)"
    assert requested == ["/pypi/puffin/json"]
    assert result["sources"][-1]["provenance"]["attribution"] == "Python Package Index"


def test_example_data_formats_differ_from_an_explicit_format_request():
    generic = interpret(
        "Our Rust tool turns structs into JSON. Which serialization crate "
        "is more popular than the rest?"
    )
    specific = interpret("Which JSON serialization library is most popular in Rust?")
    assert generic is not None and generic.standard and generic.broad
    assert specific is not None and not specific.broad
    assert "json" in specific.calls[0].options["query"]
