"""A named author is recognised however the sentence is built, and a dataset keeps its own route."""

import httpx
from fastapi.testclient import TestClient
from pydantic import JsonValue

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import collections
from pergamon.papers import PaperRoute, _authoring, interpret
from pergamon.questions import Report


def test_a_date_and_venue_between_a_possessive_byline_and_the_work_noun_keep_the_byline():
    route = interpret(
        "What DOI does Okafor, Lindqvist and Marchetti's March 1974 Annual Review paper "
        "called 'Tidal Ledgers' have?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Okafor", "Lindqvist", "Marchetti"]
    assert route.year == 1974 and route.month == 3
    assert route.subject == "Tidal Ledgers"


def test_a_byline_after_a_venue_noun_is_not_confused_with_a_venue_possessive():
    # The possessive names the society; no authored noun follows it, even past a date.
    route = interpret(
        "The Lindqvist and Marchetti paper is in the Bernoulli Society's 1974 journal."
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Lindqvist", "Marchetti"]


def test_a_question_that_asks_which_periodical_names_its_author_by_the_base_verb():
    route = interpret(
        "In which periodical did Ingrid Valdez publish her 1961 paper on sparse register "
        "allocation, and what is its DOI?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Valdez"]
    query = str(route.calls[0].options["query"])
    assert "periodical" not in query and "Valdez" in query


def test_authoring_verbs_are_recognised_in_any_regular_form_and_nothing_else():
    for verb in ("publish", "publishes", "published", "propose", "proposing", "wrote"):
        assert _authoring(verb), verb
    for verb in ("promote", "visited", "funds", "sell"):
        assert not _authoring(verb), verb


def test_a_dataset_named_before_the_paper_is_the_record_requested():
    route = collections.interpret(
        "Who created the dataset that accompanies the paper on tidal mixing between "
        "Alder Fjord and Birch Sound, and what is its DOI?"
    )
    assert route is not None and route.kind == "dataset"
    (call,) = route.calls
    assert (call.provider, call.capability) == ("datacite", "dois.search")
    assert call.options["query"] == "tidal mixing between Alder Fjord and Birch Sound"


def test_a_paper_named_before_the_dataset_stays_a_paper_search():
    route = collections.interpret(
        "Find the paper on tidal mixing in Alder Fjord and the dataset it cites."
    )
    assert route is not None and route.kind != "dataset"
    assert route.calls[0].provider == "crossref"


def _work(doi: str, title: str, given: str, family: str, month: int) -> dict[str, JsonValue]:
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"given": given, "family": family}],
        "container-title": ["Proceedings of Examples"],
        "issued": {"date-parts": [[1961, month]]},
        "published": {"date-parts": [[1961, month]]},
        "page": "100-118",
        "type": "journal-article",
        "URL": "https://doi.org/" + doi,
    }


def _ask(settings: Settings, works: list[dict[str, JsonValue]], question: str) -> Report:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.crossref.org", request.url.host
        return httpx.Response(200, json={"message": {"items": works, "total-results": len(works)}})

    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as api:
        response = api.post("/v1/ask", json={"question": question, "fresh": True})
        return Report.model_validate_json(response.raise_for_status().content)


def test_the_named_author_beats_an_index_notice_that_repeats_the_venue_noun(settings):
    works = [
        _work(
            "10.5555/notice", "Abstracts of Periodical Literature", "Ines", "Roe", 4
        ),
        _work(
            "10.5555/valdez",
            "A Method for Sparse Register Allocation",
            "Ingrid",
            "Valdez",
            8,
        ),
    ]
    report = _ask(
        settings,
        works,
        "In which periodical did Ingrid Valdez publish her 1961 paper on sparse register "
        "allocation, and what is its DOI?",
    )
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["crossref:10.5555/valdez"]
