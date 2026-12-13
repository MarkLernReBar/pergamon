"""A coordinated byline shapes the author constraint, and an ambiguous citation stays unset."""

import httpx
from fastapi.testclient import TestClient
from pydantic import JsonValue

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.papers import PaperRoute, interpret
from pergamon.questions import Report


def test_coordinated_names_before_the_work_credit_both_authors():
    route = interpret(
        "Find the Ostrowski and Delacroix paper that introduced lattice closure, the version "
        "in the Bernoulli society's journal. What DOI did it get?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Ostrowski", "Delacroix"]
    assert route.year is None
    (call,) = route.calls
    assert (call.provider, call.capability) == ("crossref", "works.search")
    query = str(call.options["query"])
    assert "Ostrowski" in query and "Delacroix" in query
    for venue in ("Bernoulli", "Society", "journal"):
        assert venue not in query, query


def test_serial_coordination_before_the_work_credits_every_author():
    route = interpret(
        "Give me the DOI and month for the Ostrowski, Delacroix and Amaral 1979 article "
        "on sparse ledgers."
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Ostrowski", "Delacroix", "Amaral"]
    assert route.year == 1979
    assert route.calls[0].options["filter"] == (
        "type:journal-article,from-pub-date:1979-01-01,until-pub-date:1980-01-01"
    )


def test_a_venue_possessive_beside_a_coordinated_byline_credits_nobody_extra():
    route = interpret(
        "The Ostrowski and Delacroix paper sits in the Bernoulli Society's journal. "
        "Which DOI belongs in the citation?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Ostrowski", "Delacroix"]


def test_an_institution_coordination_is_not_a_byline():
    route = interpret("The 1961 Bureau and Office note on register windows needs a DOI.")
    assert isinstance(route, PaperRoute)
    assert route.authors == []
    # A coordination that only names an institution before the work credits nobody.
    assert interpret("The Brandt and Okonjo University study on registers is here.") is None


def test_a_quoted_title_with_a_conjunction_credits_only_the_byline():
    route = interpret(
        "Which journal carried 'Lattice Closures and Register Windows' by Dana Roke, "
        "and what is its DOI?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Roke"]
    assert route.subject == "Lattice Closures and Register Windows"


def _work(doi: str, title: str, surnames: list[str], year: int, month: int) -> dict[str, JsonValue]:
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"given": "Ines", "family": surname} for surname in surnames],
        "container-title": ["Proceedings of Examples"],
        "issued": {"date-parts": [[year, month]]},
        "published": {"date-parts": [[year, month]]},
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


def test_two_attributed_papers_return_candidates_rather_than_a_guess(settings):
    works = [
        _work(
            "10.5555/first",
            "Sparse ledgers in clearing houses",
            ["Ostrowski", "Delacroix"],
            1979,
            3,
        ),
        _work(
            "10.5555/second",
            "Sparse ledgers in clearing networks",
            ["Ostrowski", "Delacroix"],
            1979,
            7,
        ),
    ]
    report = _ask(
        settings,
        works,
        "Find the Ostrowski and Delacroix 1979 article on sparse ledgers in a journal. "
        "What DOI should the citation carry, and what month did it run?",
    )
    assert report.status == "partial"
    assert sorted(row.key for row in report.rows) == [
        "crossref:10.5555/first",
        "crossref:10.5555/second",
    ]
    for row in report.rows:
        assert {cell.confidence for cell in row.fields.values()} == {"candidate"}
    assert report.guidance == "Use the cited fields only. Review missing evidence and conflicts."
    assert any(
        "Several papers fit this citation" in note for note in report.coverage.limitations
    )
