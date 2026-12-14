"""A quoted title with several bibliographic matches, and a preprint named by an abbreviation.

Records are invented so the assertions test the mechanism (which record is chosen and on
what evidence), not a memorised publication.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
from fastapi.testclient import TestClient
from pydantic import JsonValue

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.papers import PaperRoute, interpret
from pergamon.questions import Report

TITLE = "On the Thermal Conductivity of Layered Graphite Films at Low Pressure"


def _work(doi: str, title: str, surname: str, year: int) -> dict[str, JsonValue]:
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"given": "Ines", "family": surname}],
        "container-title": ["Journal of Examples"],
        "issued": {"date-parts": [[year, 4]]},
        "published": {"date-parts": [[year, 4]]},
        "page": "100-118",
        "type": "journal-article",
        "URL": "https://doi.org/" + doi,
    }


def _ask(settings: Settings, handler: Callable[[httpx.Request], httpx.Response], q: str) -> Report:
    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as api:
        response = api.post("/v1/ask", json={"question": q, "fresh": True})
        return Report.model_validate_json(response.raise_for_status().content)


def _crossref(works: list[dict[str, JsonValue]]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.crossref.org", request.url.host
        return httpx.Response(200, json={"message": {"items": works, "total-results": len(works)}})

    return handler


QUESTION = f'Who authored "{TITLE}", in which journal did it appear, and what is its DOI?'


def test_a_shorter_title_that_the_quoted_title_contains_does_not_tie_with_the_cited_work(settings):
    works = [
        _work("10.5555/cited", TITLE, "Varga", 1971),
        # Every word of this title appears in the question, but it names far less than the
        # quoted title does.
        _work("10.5555/other", "Thermal conductivity", "Okafor", 1984),
    ]
    report = _ask(settings, _crossref(works), QUESTION)
    assert report.status == "complete"
    (row,) = report.rows
    assert row.key == "crossref:10.5555/cited"
    assert row.fields["doi"].value == "10.5555/cited"
    assert row.fields["venue"].value == "Journal of Examples"
    assert {cell.confidence for cell in row.fields.values()} == {"direct"}


def test_an_exact_title_outranks_a_title_that_only_shares_its_words(settings):
    works = [
        _work("10.5555/near", "Thermal Conductivity of Layered Graphite Films", "Okafor", 1984),
        _work("10.5555/cited", TITLE, "Varga", 1971),
    ]
    report = _ask(settings, _crossref(works), QUESTION)
    assert [row.key for row in report.rows] == ["crossref:10.5555/cited"]


def test_two_records_with_the_quoted_title_and_different_authors_stay_unresolved(settings):
    works = [
        _work("10.5555/first", TITLE, "Varga", 1971),
        _work("10.5555/second", TITLE, "Okafor", 1984),
    ]
    report = _ask(settings, _crossref(works), QUESTION)
    assert report.status == "partial"
    assert sorted(row.key for row in report.rows) == [
        "crossref:10.5555/first",
        "crossref:10.5555/second",
    ]
    for row in report.rows:
        assert {cell.confidence for cell in row.fields.values()} == {"candidate"}
    assert any("Several papers fit this citation" in n for n in report.coverage.limitations)


ABBREVIATION = (
    "Which arXiv paper introduced LATTICEQ, a recurrent kernel sampling method for sparse "
    "graphs? Give its title, first author, arXiv number and the year it was first submitted."
)


def _entry(identifier: str, title: str, summary: str, published: str, author: str) -> str:
    return (
        "<entry>"
        f"<id>http://arxiv.org/abs/{identifier}</id>"
        f"<title>{title}</title>"
        f"<summary>{summary}</summary>"
        f"<published>{published}</published>"
        f"<updated>{published}</updated>"
        f"<author><name>{author}</name></author>"
        "<arxiv:primary_category xmlns:arxiv='http://arxiv.org/schemas/atom' term='cs.LG'/>"
        "</entry>"
    )


def _feed(entries: list[str]) -> str:
    return (
        "<feed xmlns='http://www.w3.org/2005/Atom' "
        "xmlns:opensearch='http://a9.com/-/spec/opensearch/1.1/'>"
        f"<opensearch:totalResults>{len(entries)}</opensearch:totalResults>"
        + "".join(entries)
        + "</feed>"
    )


def _arxiv(entries: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "export.arxiv.org", request.url.host
        return httpx.Response(200, text=_feed(entries))

    return handler


ORIGIN = _entry(
    "1801.00001v1",
    "LATTICEQ: Kernel Sampling over Sparse Graphs",
    "We introduce a recurrent kernel sampling method called LATTICEQ for sparse graphs.",
    "2018-01-02T10:00:00Z",
    "Rhea Marsh",
)
APPLIED = _entry(
    "2105.00002v1",
    "Applying LATTICEQ to road networks",
    "We present a case study. LATTICEQ is a recurrent kernel sampling method for sparse "
    "graphs that we apply to road networks.",
    "2021-05-03T10:00:00Z",
    "Tomas Weiss",
)


def test_an_abbreviation_with_its_description_reaches_the_preprint_that_introduces_it():
    route = interpret(ABBREVIATION)
    assert isinstance(route, PaperRoute)
    assert route.calls[0].provider == "arxiv"
    assert route.acronyms == ["LATTICEQ"]
    query = str(route.calls[0].options["query"])
    assert "all:latticeq" in query and "all:kernel" in query
    # Words that ask for fields of the record describe the request, not the work.
    assert "number" not in route.clues and "submitted" not in route.clues


def test_the_abstract_that_announces_the_abbreviation_selects_the_preprint(settings):
    report = _ask(settings, _arxiv([APPLIED, ORIGIN]), ABBREVIATION)
    assert report.status == "complete"
    (row,) = report.rows
    assert row.fields["title"].value == "LATTICEQ: Kernel Sampling over Sparse Graphs"
    assert row.fields["authors"].value == ["Rhea Marsh"]
    assert str(row.fields["published_at"].value).startswith("2018-01-02")
    assert row.fields["identifiers"].value["arxiv"].endswith("1801.00001v1")
    assert any("cannot establish historical priority" in n for n in report.coverage.limitations)


def test_two_preprints_that_both_announce_the_abbreviation_stay_unresolved(settings):
    rival = _entry(
        "1809.00003v1",
        "LATTICEQ for streaming graphs",
        "We propose a recurrent kernel sampling method named LATTICEQ for sparse graphs.",
        "2018-09-04T10:00:00Z",
        "Pia Lund",
    )
    report = _ask(settings, _arxiv([ORIGIN, rival]), ABBREVIATION)
    assert report.status == "partial"
    assert len(report.rows) == 2
    for row in report.rows:
        assert {cell.confidence for cell in row.fields.values()} == {"candidate"}
    assert any("Several preprints state" in n for n in report.coverage.limitations)


def test_a_record_without_the_stated_abbreviation_is_never_selected(settings):
    unrelated = _entry(
        "1802.00004v1",
        "Kernel sampling over sparse graphs",
        "We introduce a recurrent kernel sampling method for sparse graphs.",
        "2018-02-05T10:00:00Z",
        "Una Berg",
    )
    report = _ask(settings, _arxiv([unrelated]), ABBREVIATION)
    assert report.status != "complete"
    assert not any(row.fields["title"].confidence == "direct" for row in report.rows)
