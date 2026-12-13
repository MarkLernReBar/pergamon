"""A described job names no project, and a connector is never a project name.

The request states what it needs a project *for*; the words it uses to say that
are the job's words, not the project's identifier.  These tests pin the two
directions of that rule:

* a grammar word or a category modifier in a name slot is prose, so the request
  is resolved by the job it describes, from published registry evidence and
  usage, and never by looking up the prose as a package;
* a literal name is taken as written - quoted, an install target, a scoped
  coordinate, a publisher possessive, or a naming act - and keeps its exact
  lookup.

Catalogs and questions here are invented, so the rules are exercised without a
real project and without any network read.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents.software_media import PackageRoute
from pergamon.intents.software_media import interpret as route_package
from pergamon.packages import interpret
from pergamon.questions import Report
from pergamon.research import RecordCall

# Words that can only be part of the sentence, never the name of a project.
GRAMMAR = frozenset(
    "a an the that this which what when where why how and or but if then than because "
    "since while before after during about for with without from into onto over under "
    "through via to of on in at by per also just very most more less such other".split()
)


def _app(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> Report:
    response = api.post("/v1/ask", json={"question": question, "fresh": True})
    return Report.model_validate_json(response.raise_for_status().content)


def _query_words(call: RecordCall) -> set[str]:
    text = " ".join(value for value in call.options.values() if isinstance(value, str))
    return {word for word in text.casefold().split() if word}


def test_a_connector_before_a_job_clause_is_not_the_project(settings: Settings) -> None:
    settings.enable_ask = True
    searches: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "en.wikipedia.org":
            searches.append(str(request.url.params["gsrsearch"]))
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "pageid": 3,
                                "title": "Ledgerline (software)",
                                "extract": "Ledgerline is a library for the Python programming "
                                "language that works with numeric arrays.",
                                "fullurl": "https://example.invalid/ledgerline",
                            },
                            {
                                "pageid": 4,
                                "title": "Before (software)",
                                "extract": "Before is a package for the Python programming "
                                "language that imports modules.",
                                "fullurl": "https://example.invalid/before",
                            },
                        ],
                        "searchinfo": {"totalhits": 2},
                    }
                },
            )
        assert request.url.host == "pypi.org"
        assert request.url.path == "/pypi/ledgerline/json"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "Ledgerline",
                    "summary": "Numeric arrays for Python",
                    "home_page": "https://example.invalid/ledgerline",
                }
            },
        )

    question = (
        "Most analysts install one standard library before they work with numeric arrays "
        "in Python. Which is it, and what one-line description does its index entry carry?"
    )
    with _app(settings, handler) as api:
        result = _ask(api, question)

    assert result.status == "complete"
    assert result.rows[0].key == "Ledgerline"
    assert result.rows[0].fields["summary"].value == "Numeric arrays for Python"
    # The reference search carries the job the request describes, not the
    # connective that introduces it.
    assert len(searches) == 1
    words = {word for word in searches[0].casefold().split()}
    assert "numeric" in words
    assert not words & GRAMMAR, words


@pytest.mark.parametrize(
    ("question", "provider", "capability", "subject"),
    (
        (
            "A Node.js project needs a small library to validate postal codes. "
            "Which one should it add?",
            "npmjs",
            "packages.search",
            "postal",
        ),
        (
            "Ruby teams usually pick one gem for reading spreadsheets. Which gem is it?",
            "rubygems",
            "gems.search",
            "spreadsheet",
        ),
        (
            "Rust services reach for one crate when they must compress images. Which crate is it?",
            "crates",
            "crates.search",
            "compress",
        ),
    ),
)
def test_the_purpose_clause_carries_the_job_in_each_ecosystem(
    question: str, provider: str, capability: str, subject: str
) -> None:
    clue = interpret(question)
    assert clue is not None, question
    assert (clue.calls[0].provider, clue.calls[0].capability) == (provider, capability)
    # No record read by an identifier taken from the sentence.
    assert not any(c.capability.endswith(".get") for c in clue.calls)
    words = _query_words(clue.calls[0])
    assert subject in words, words
    assert not words & GRAMMAR, words


def test_a_single_word_after_the_connective_names_one_record() -> None:
    # "the record for dome" states an identifier, not a job, so no job clue is
    # invented for it and the package domain keeps the request.
    assert interpret("Show me the crates.io entry for dome, including its summary.") is None


def test_a_publisher_possessive_is_the_literal_name() -> None:
    route = route_package(
        "A Java project wants Acme's Timber: what artifact coordinate does it declare, "
        "and how is the short name recorded there?"
    )
    assert isinstance(route, PackageRoute)
    assert route.selection == "coordinate"
    assert route.vendor == "Acme"
    assert route.subject == "timber"
    assert route.calls[0].options == {"query": "a:timber"}


def test_a_bare_lowercase_name_after_the_category_noun_is_still_a_name() -> None:
    route = route_package("What is the homepage of the Python package ledgerline?")
    assert route is not None
    assert route.calls[0].options == {"project": "ledgerline"}


def test_a_naming_act_states_the_name_origin() -> None:
    clue = interpret(
        "Which Node.js utility library was named by fusing 'fern' and 'heath'? "
        "What does its package record describe?"
    )
    assert clue is not None
    assert clue.blend == ("fern", "heath")
    assert clue.calls[0].provider == "npmjs"


def test_a_description_of_a_fusion_does_not_state_the_name_origin() -> None:
    # The spelling is not reported, only asked for, so the request stays a
    # clarification instead of a search for an invented name.
    assert (
        interpret("Which Node.js library fuses the words 'moor' and 'land' into one name?") is None
    )


def test_the_fused_name_is_confirmed_in_the_registry(settings: Settings) -> None:
    settings.enable_ask = True
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "registry.npmjs.org"
        queries.append(str(request.url.params["text"]))
        return httpx.Response(
            200,
            json={
                "objects": [
                    {
                        "package": {
                            "name": "fernheath",
                            "description": "Helpers for fern and heath trees.",
                            "links": {"npm": "https://example.invalid/fernheath"},
                        },
                        "downloads": {"monthly": 3_000_000},
                    },
                    {
                        "package": {
                            "name": "fernheath-cli",
                            "description": "Command line reader for fernheath.",
                            "links": {"npm": "https://example.invalid/fernheath-cli"},
                        },
                        "downloads": {"monthly": 4_000},
                    },
                ],
                "total": 2,
            },
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "Which Node.js utility library was named by fusing 'fern' and 'heath'? "
            "What does its package record describe?",
        )

    assert queries[0] == "fe" and queries[-1] == "fernheath"
    assert result.status == "complete"
    assert result.rows[0].key == "fernheath"


def test_the_project_its_audience_adopts_is_the_implementation(settings: Settings) -> None:
    settings.enable_ask = True

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "rubygems.org"
        return httpx.Response(
            200,
            json=[
                {
                    # Shared contract every HTML parser in the ecosystem builds on:
                    # the most downloaded record, and not the parser itself.
                    "name": "marklet-contract",
                    "info": "Common interface for HTML parser libraries",
                    "project_uri": "https://example.invalid/gems/marklet-contract",
                    "downloads": 9_000_000,
                },
                {
                    "name": "scribeform",
                    "info": "Parses HTML documents into a queryable tree",
                    "project_uri": "https://example.invalid/gems/scribeform",
                    "downloads": 6_000_000,
                },
                {
                    "name": "pagetidy",
                    "info": "Parses HTML documents and reports broken tags",
                    "project_uri": "https://example.invalid/gems/pagetidy",
                    "downloads": 400_000,
                },
            ],
        )

    with _app(settings, handler) as api:
        result = _ask(
            api,
            "For reading HTML documents, Ruby teams usually pick one gem. "
            "Which gem is it, and how does its catalog record describe it?",
        )

    assert result.status == "complete"
    row = result.rows[0]
    assert row.key == "scribeform"
    assert row.fields["summary"].value == "Parses HTML documents into a queryable tree"


def test_framing_words_are_separate_from_the_technical_subject():
    from pergamon.packages import _job_terms

    assert _job_terms("we tackle cross-platform charts") == ["cross", "platform", "chart"]
    assert _job_terms("we touch binary vectors") == ["binary", "vector"]
    assert _job_terms("touch screen displays") == ["touch", "screen", "display"]
