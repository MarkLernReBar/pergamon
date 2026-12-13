"""A citation question names people in prose, and a named work must match every one of them."""

from typing import Any

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.papers import PaperRoute, _recorded_surnames, _same_work, interpret
from pergamon.research import Record
from pergamon.run import Pick


def test_indexed_author_initials_do_not_become_surnames():
    def entry(identifier, author):
        return Pick(
            0,
            Record(
                id=identifier,
                title="Properties of ice",
                kind="publication",
                facts={"authors": [author]},
            ),
        )

    first = entry("pubmed:1", "Nolan AF")
    other = entry("europepmc:MED:2", "Lin AF.")
    same = entry("crossref:3", "Ada F. Nolan")
    assert _recorded_surnames(first) == {"nolan"}
    assert not _same_work(first, other)
    assert _same_work(first, same)


def test_requested_pmid_uses_pubmed_for_author_in_prose():
    task = "In 1975 Ava Nelson published an article on city neighborhoods. What PMID did it get?"
    route = interpret(task)
    assert isinstance(route, PaperRoute)
    assert route.calls[0].provider == "pubmed"
    assert route.calls[0].options["query"] == "Nelson[Author] AND 1975[dp]"


def _work(
    doi: str,
    title: str,
    authors: list[tuple[str, str]],
    year: int,
    month: int = 5,
    venue: str = "Journal of Examples",
) -> dict[str, Any]:
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"given": given, "family": family} for given, family in authors],
        "container-title": [venue],
        "issued": {"date-parts": [[year, month]]},
        "published": {"date-parts": [[year, month]]},
        "page": "11-24",
        "type": "journal-article",
        "URL": "https://doi.org/" + doi,
        "ISSN": ["1234-5678"],
    }


def _ask(settings: Settings, works: list[dict[str, Any]], question: str) -> dict[str, Any]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.crossref.org", request.url.host
        return httpx.Response(200, json={"message": {"items": works, "total-results": len(works)}})

    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as api:
        response = api.post("/v1/ask", json={"question": question, "fresh": True})
        return response.raise_for_status().json()


def test_a_coordinated_possessive_credits_every_author():
    route = interpret(
        "Fenwick and Aluko's paper that introduced sparse ledgers came out in the Royal "
        "Statistical Society's journal. Find that version: its DOI and publication month."
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Fenwick", "Aluko"]
    assert route.year is None
    query = str(route.calls[0].options["query"])
    assert "Fenwick" in query and "Aluko" in query
    # Venue scaffolding and request wording do not become search terms.
    for noise in ("Royal", "Statistical", "Society", "version", "month", "publication"):
        assert noise not in query, query


def test_a_serial_possessive_credits_every_author():
    route = interpret(
        "The DOI for Okafor, Fenwick and Aluko’s 1979 article on sparse ledgers, please."
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Okafor", "Fenwick", "Aluko"]
    assert route.year == 1979


def test_an_author_named_in_prose_shapes_the_query_and_the_year_window():
    route = interpret(
        "In 1968 Ida Fenwick published a two-page note in a society's proceedings laying out "
        "the lattice closure idea for thin graphs. What title is it indexed under, and what "
        "DOI does it have?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Fenwick"]
    assert route.year == 1968
    (call,) = route.calls
    assert call.options["filter"] == (
        "type:journal-article,from-pub-date:1968-01-01,until-pub-date:1969-01-01"
    )
    query = str(call.options["query"])
    assert "Fenwick" in query
    for noise in ("indexed", "assigned", "two"):
        assert noise not in query, query


def test_a_possessive_title_keeps_both_the_author_and_the_quoted_work():
    route = interpret(
        "Locate the journal version of Ada Fenwick's 'Sparse ledgers for thin graphs', the "
        "original article rather than a later book reprint. Which journal carried it, and "
        "what month and year did it run?"
    )
    assert isinstance(route, PaperRoute)
    assert route.subject == "Sparse ledgers for thin graphs"
    assert route.authors == ["Fenwick"]
    query = str(route.calls[0].options["query"])
    assert query.startswith("Sparse ledgers for thin graphs")
    assert "Fenwick" in query


def test_a_possessive_naming_a_venue_credits_nobody():
    route = interpret(
        "Which journal did the 1961 note on register windows appear in, and what is its DOI?"
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == []
    held = interpret(
        "The note on register windows in the Bureau of Standards's monthly bulletin needs a "
        "DOI, and the 1961 journal record will do."
    )
    assert isinstance(held, PaperRoute)
    assert held.authors == []


def test_every_named_author_is_required_and_a_namesake_notice_is_refused(settings):
    works = [
        _work("10.5555/memorial", "Ruth Aluko (1950-2024).", [("Peter", "Aluko")], 2024, 2),
        _work("10.5555/only-aluko", "Sparse ledgers in practice", [("Ruth", "Aluko")], 1979, 4),
        _work(
            "10.5555/right",
            "Sparse ledgers for market clearing",
            [("Ada", "Fenwick"), ("Ruth", "Aluko")],
            1979,
            3,
        ),
    ]
    report = _ask(
        settings,
        works,
        "Fenwick and Aluko's paper that introduced sparse ledgers appeared in a journal. "
        "Which DOI and which publication month belong in the citation?",
    )
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/right"
    assert row["fields"]["published_at"]["value"] == "1979-03"
    assert row["fields"]["authors"]["value"] == ["Ada Fenwick", "Ruth Aluko"]


def test_a_middle_name_does_not_stand_in_for_the_surname(settings):
    works = [
        _work(
            "10.5555/namesake",
            "Lattice closure and its uses",
            [("Peter", "Fenwick Lee")],
            1971,
        ),
        _work(
            "10.5555/correct",
            "Lattice closure in thin graphs",
            [("Ada", "Fenwick")],
            1971,
        ),
    ]
    report = _ask(
        settings,
        works,
        "Ada Fenwick's 1971 paper on lattice closure appeared in a journal. Which journal "
        "was it, and what DOI should the citation carry?",
    )
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/correct"
    assert row["fields"]["title"]["value"] == "Lattice closure in thin graphs"


def test_a_title_that_only_repeats_the_author_is_not_the_described_work(settings):
    works = [
        _work("10.5555/notice", "Ada Fenwick", [("Ada", "Fenwick")], 1984),
        _work(
            "10.5555/paper",
            "Sparse ledgers for market clearing",
            [("Ada", "Fenwick")],
            1984,
        ),
    ]
    report = _ask(
        settings,
        works,
        "Ada Fenwick's 1984 paper on sparse ledgers for market clearing appeared in a "
        "journal. Which DOI belongs in the citation?",
    )
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/paper"
