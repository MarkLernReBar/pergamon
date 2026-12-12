"""A general-purpose request must not be answered by a single-purpose component.

Registry search returns whatever carries the capability vocabulary, including
plugins, adapters and vendor SDK loggers whose own description binds them to one
host library or transport - sometimes to exactly the feature the request rules
out.  These cases use invented catalogs: the rule reads the structure of a
description (what the project says it is for), not the name of any product.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.packages import _binds_other, _content, interpret
from pergamon.research import Record
from pergamon.run import Pick

GENERAL_REQUEST = (
    "Our Node.js service needs a general-purpose logger, not one tied to a single "
    "transport. Which long-established package should the team use, and how does its "
    "listing sum up what it logs?"
)

FOCUSED_REQUEST = (
    "Which npm package is the Fireline transport that sends logs to Google Cloud, and "
    "what does its own description say?"
)


def _package(name: str, description: str, monthly: int, keywords: list[str] | None = None):
    return {
        "package": {
            "name": name,
            "description": description,
            "links": {"npm": f"https://example.invalid/{name}"},
            "keywords": keywords or [],
        },
        "downloads": {"monthly": monthly, "weekly": monthly // 4},
    }


def _app(settings, objects):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request):
        assert request.url.host == "registry.npmjs.org"
        return httpx.Response(200, json={"objects": objects, "total": len(objects)})

    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> dict[str, object]:
    return api.post("/v1/ask", json={"question": question, "fresh": True}).raise_for_status().json()


def _rec(title: str, summary: str) -> Pick:
    return Pick(
        0,
        Record(
            id=title,
            kind="entity",
            title=title,
            identifiers={},
            facts={"summary": summary, "entity_type": "npm_package"},
        ),
    )


def test_general_request_rejects_a_package_bound_to_one_host(settings):
    """The recalled failure: a plugin matching the request's wording beat the tool."""
    settings.enable_ask = True
    objects = [
        _package("jetstream", "A logger for just about everything.", 40_000_000, ["logging"]),
        _package(
            "harbor-gcp",
            "A nest-logging logger adapter which uses Jetstream to log to one cloud provider.",
            90,
        ),
        _package("harbor-types", "Common Type Signatures for @harbor/logger", 400_000),
        _package("tally", "yet another logging logger", 120),
    ]
    assert interpret(GENERAL_REQUEST).broad  # type: ignore[union-attr]

    with _app(settings, objects) as api:
        result = _ask(api, GENERAL_REQUEST)

    assert result["status"] == "complete"
    assert [row["key"] for row in result["rows"]] == ["jetstream"]


def test_a_single_purpose_component_is_preferred_when_it_is_what_was_asked_for(settings):
    """Focused plugin capability is preserved: only a broad request applies the filter."""
    settings.enable_ask = True
    clue = interpret(FOCUSED_REQUEST)
    assert clue is not None and clue.registry == "npmjs" and not clue.broad
    objects = [
        _package("jetstream", "A logger for just about everything.", 40_000_000, ["logging"]),
        _package("cloudwire", "Fireline transport that sends logs to Google Cloud.", 20),
    ]
    with _app(settings, objects) as api:
        result = _ask(api, FOCUSED_REQUEST)

    assert result["status"] == "complete"
    assert [row["key"] for row in result["rows"]] == ["cloudwire"]


def test_a_feature_the_request_rules_out_is_not_evidence_for_anyone():
    """Otherwise the record advertising the excluded feature scores highest."""
    excluded = _content(GENERAL_REQUEST)
    assert {"logger", "general", "purpose"} <= excluded
    assert not {"tied", "single", "transport"} & excluded
    # A word that also appears in a positive clause keeps its weight.
    assert "parser" in _content("not a JSON parser, but a general parser of records")
    assert "json" not in _content("not a JSON parser, but a general parser of records")


@pytest.mark.parametrize(
    "title,summary,bound",
    [
        ("acme", "A logger for just about everything.", False),
        ("acme", "A logger for Windows, Linux and macOS.", False),
        ("acme", "A platform for writing concurrent I/O applications.", False),
        ("acme", "A runtime for evented TCP/IP servers.", False),
        ("acme", "A logger for Node.js, Python and Go.", False),
        ("acme", "Pluggable logger with adapters for any destination.", False),
        ("acme", "Modern API design for structured logging.", False),
        ("acme", "A general-purpose logging SDK for Node.js.", False),
        ("acme", "A logger adapter which uses the Pocket logger to ship records.", True),
        ("acme", "Logger bindings for the Quasar SDK.", True),
        ("acme", "A wrapper around the Lumen logging client.", True),
        ("acme", "Common Type Signatures for @quasar/logger", True),
        ("acme", "Writes structured events to the Northwind ingestion API.", True),
        ("kafka-shipper", "A logger for Kafka.", True),
        ("acme", "Logging utility used by the Contoso Cloud SDK.", True),
        ("acme", "A logger abstraction for libraries.", True),
    ],
)
def test_component_wording_recognised_without_naming_products(title, summary, bound):
    assert _binds_other(_rec(title, summary)) is bound


def test_equal_general_records_are_reported_as_unresolved(settings):
    settings.enable_ask = True
    objects = [
        _package("north", "A logger for just about everything.", 5_000_000),
        _package("south", "A logger for just about anything.", 5_000_000),
    ]
    with _app(settings, objects) as api:
        result = _ask(api, GENERAL_REQUEST)

    assert result["status"] != "complete"
    assert not result["rows"]
    assert any("does not single one out" in note for note in result["coverage"]["limitations"])
