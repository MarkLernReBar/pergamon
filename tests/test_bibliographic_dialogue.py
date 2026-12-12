"""Regression cases for long, contextual bibliography questions.

Each case uses invented records so the assertions test the mechanism (which
record is selected and on what evidence), not a memorised real publication.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon import papers
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.papers import PaperRoute

ATOM = "http://www.w3.org/2005/Atom"


def _entry(
    *, identifier: str, title: str, published: str, categories: list[str], primary: str
) -> str:
    terms = "".join(f"<category term='{term}'/>" for term in categories)
    return (
        "<entry>"
        f"<id>{identifier}</id>"
        f"<title>{title}</title>"
        f"<summary>Abstract of {title}.</summary>"
        f"<published>{published}</published>"
        f"<updated>{published}</updated>"
        "<author><name>A. Author</name></author>"
        f"{terms}"
        f"<arxiv:primary_category xmlns:arxiv='http://arxiv.org/schemas/atom' term='{primary}'/>"
        "</entry>"
    )


def _crossref(
    doi: str,
    title: str,
    family: str,
    year: int,
    *,
    month: int = 3,
    venue: str = "Journal of Examples",
    page: str = "12-20",
    record_type: str = "journal-article",
) -> dict[str, Any]:
    return {
        "DOI": doi,
        "title": [title],
        "author": [{"given": "Dana", "family": family}],
        "container-title": [venue],
        "issued": {"date-parts": [[year, month]]},
        "published": {"date-parts": [[year, month]]},
        "page": page,
        "type": record_type,
        "URL": "https://doi.org/" + doi,
        "ISSN": ["1234-5678"],
    }


def _openalex(
    identifier: str, title: str, doi: str, year: int, citations: int, venue: str
) -> dict[str, Any]:
    return {
        "id": "https://openalex.org/" + identifier,
        "doi": doi,
        "display_name": title,
        "publication_year": year,
        "type": "preprint",
        "primary_location": {
            "landing_page_url": doi,
            "source": {"display_name": venue},
        },
        "authorships": [{"author": {"display_name": "A. Author"}}],
        "cited_by_count": citations,
        "open_access": {"oa_status": "green"},
        "publication_date": f"{year}-05-04",
    }


def _ask(settings: Settings, handler: Any, question: str) -> tuple[dict[str, Any], list[str]]:
    requests: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.host + request.url.path)
        return handler(request)

    settings.enable_ask = True
    http_transport = httpx.MockTransport(record)
    app = create_app(settings, http_transport=http_transport, resolve_dns=False)
    with TestClient(app) as api:
        response = api.post("/v1/ask", json={"question": question, "fresh": True})
        return response.raise_for_status().json(), requests


def test_a_long_contextual_question_becomes_one_bounded_search():
    route = papers.interpret(
        "I am finishing a bibliography entry for Dana Whitfield's 1987 paper that set out "
        "the ladder automata closure results. Which journal carried it, and what DOI belongs "
        "in the citation?"
    )
    assert isinstance(route, PaperRoute)
    (call,) = route.calls
    assert (call.provider, call.capability) == ("crossref", "works.search")
    assert route.authors == ["Whitfield"]
    assert route.year == 1987
    assert call.options["limit"] == 20
    assert call.options["filter"] == (
        "type:journal-article,from-pub-date:1987-01-01,until-pub-date:1988-01-01"
    )
    assert "whitfield" in str(call.options["query"]).casefold()
    assert "ladder" in str(call.options["query"]).casefold()


def test_initials_shape_an_author_only_next_to_an_authored_object():
    described = papers.interpret(
        "The 1961 note in which J. C. R. Lick described register windows is worth citing: "
        "which journal published it and what is the DOI?"
    )
    assert isinstance(described, PaperRoute)
    assert described.authors == ["Lick"]
    unrelated = papers.interpret(
        "The 1961 note on register windows was published by the U.S. Bureau of Standards. "
        "Which journal carried it and what is the DOI?"
    )
    assert isinstance(unrelated, PaperRoute)
    assert unrelated.authors == []


def test_two_named_authors_are_both_required():
    route = papers.interpret(
        "I need the DOI and the journal for the 1994 article by Ashby and Beer that "
        "introduced adaptive resonance in citation form."
    )
    assert isinstance(route, PaperRoute)
    assert route.authors == ["Ashby", "Beer"]
    assert route.year == 1994


def test_a_quoted_title_stays_in_the_query():
    route = papers.interpret(
        "What journal carried the paper 'Bounded registers and their uses' by Dana Roke, "
        "and what is its DOI?"
    )
    assert isinstance(route, PaperRoute)
    assert route.subject == "Bounded registers and their uses"
    assert route.authors == ["Roke"]
    assert str(route.calls[0].options["query"]).startswith("Bounded registers and their uses")


def test_a_described_preprint_searches_notable_works_of_its_year():
    route = papers.interpret(
        "The 2017 preprint that introduced the register transformer needs a citation: "
        "I want its preprint identifier and the subject classifications it was filed under."
    )
    assert isinstance(route, PaperRoute)
    assert route.identify == "contribution"
    assert route.year == 2017
    call = route.calls[0]
    assert (call.provider, call.capability) == ("openalex", "works.search")
    assert call.options["filter"] == "publication_year:2017,cited_by_count:>1000"


@pytest.mark.parametrize(
    "question",
    (
        "Find papers about ladder automata published between 2018 and 2020",
        "Find the paper 'Bounded registers and their uses' published in 2017",
        "Find paper towels for the office",
        "Which journal published the paper on my desk?",
        "Book a flight to Chicago",
    ),
)
def test_questions_without_a_named_work_are_left_to_other_rules(question: str):
    assert papers.interpret(question) is None


def test_selection_needs_author_and_year_evidence_not_search_rank(settings):
    works = [
        _crossref("10.5555/errata", "Errata in ladder automata", "Whitfield", 1987),
        _crossref("10.5555/other", "Unrelated automata survey", "Okafor", 1987),
        _crossref(
            "10.5555/right", "Ladder automata and their closure properties", "Whitfield", 1987
        ),
        _crossref("10.5555/later", "A survey of ladder automata applications", "Whitfield", 1988),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 4}})

    report, _ = _ask(
        settings,
        handler,
        "Dana Whitfield's 1987 paper on ladder automata closure appeared in a journal. "
        "Which journal was it, and what DOI should the citation carry?",
    )
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/right"
    assert row["fields"]["venue"]["value"] == "Journal of Examples"
    assert row["fields"]["published_at"]["value"].startswith("1987-03")
    assert row["fields"]["title"]["confidence"] == "direct"


def test_a_foreign_language_title_is_selected_and_reported_as_printed(settings):
    works = [
        _crossref(
            "10.5555/deutsch",
            "Elektrodynamik bewegter Körper",
            "Weber",
            1961,
            venue="Zeitschrift für Physik",
            page="7-23",
        ),
        _crossref(
            "10.5555/waerme",
            "Zur Theorie der Wärmeleitung",
            "Weber",
            1961,
            venue="Zeitschrift für Physik",
            page="31-40",
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 2}})

    report, _ = _ask(
        settings,
        handler,
        "August Weber's 1961 paper on the electrodynamics of moving bodies is a standard "
        "reference. Which journal and DOI should I cite?",
    )
    (row,) = report["rows"]
    assert row["fields"]["title"]["value"] == "Elektrodynamik bewegter Körper"
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/deutsch"


def test_a_work_split_across_issues_keeps_one_row_and_the_first_part(settings):
    works = [
        _crossref(
            "10.5555/part2", "Bounded registers and their uses", "Whitfield", 1989, page="41-58"
        ),
        _crossref(
            "10.5555/part1", "Bounded registers and their uses", "Whitfield", 1989, page="9-24"
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 2}})

    report, _ = _ask(
        settings,
        handler,
        "Dana Whitfield's 1989 paper on bounded registers appeared in a journal. "
        "Which journal, and what DOI?",
    )
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/part1"
    assert any("more than one DOI" in note for note in report["coverage"]["limitations"])


def test_undecidable_candidates_are_bounded_and_marked(settings):
    works = [
        _crossref("10.5555/one", "Bounded registers and their uses", "Whitfield", 1988, page="1-9"),
        _crossref("10.5555/two", "Ladder automata closure", "Whitfield", 1988, page="10-20"),
        _crossref("10.5555/three", "Automata in practice", "Whitfield", 1988, page="21-30"),
        _crossref("10.5555/four", "Closure results revisited", "Whitfield", 1988, page="31-40"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 4}})

    report, _ = _ask(
        settings,
        handler,
        "Dana Whitfield's 1988 paper appeared in a journal. Which journal was it, and what "
        "DOI belongs in the citation?",
    )
    assert report["status"] == "partial"
    assert 1 < len(report["rows"]) <= 3
    assert all(row["fields"]["title"]["confidence"] == "candidate" for row in report["rows"])


def test_a_described_contribution_resolves_the_preprint_record(settings):
    results = [
        _openalex(
            "W9",
            "Register machines that learn",
            "https://doi.org/10.48550/arxiv.9901.00001",
            1999,
            50000,
            "arXiv",
        ),
        *[
            _openalex(
                f"W{index}",
                f"Unrelated register study {index}",
                f"https://doi.org/10.5555/{index}",
                1999,
                100 * index,
                "Journal of Examples",
            )
            for index in range(1, 8)
        ],
    ]
    atom = (
        "<feed xmlns='http://www.w3.org/2005/Atom' "
        "xmlns:opensearch='http://a9.com/-/spec/opensearch/1.1/'>"
        "<opensearch:totalResults>1</opensearch:totalResults>"
        + _entry(
            identifier="http://arxiv.org/abs/9901.00001v2",
            title="Register machines that learn",
            published="1999-05-04T00:00:00Z",
            categories=["cs.LO", "cs.AI"],
            primary="cs.LO",
        )
        + "</feed>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=atom)
        return httpx.Response(200, json={"meta": {"count": len(results)}, "results": results})

    report, requests = _ask(
        settings,
        handler,
        "The 1999 preprint that introduced the register transformer needs a citation: its "
        "preprint identifier and the subject classifications it was filed under.",
    )
    assert requests.count("api.openalex.org/works") == 1
    assert requests.count("export.arxiv.org/api/query") == 1
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["arxiv"].endswith("9901.00001v2")
    assert row["fields"]["labels"]["value"] == ["cs.LO", "cs.AI"]
    assert row["fields"]["primary_category"]["value"] == "cs.LO"
    assert row["fields"]["title"]["value"] == "Register machines that learn"


def test_a_described_contribution_without_a_dominant_work_stays_open(settings):
    results = [
        _openalex(
            f"W{index}",
            f"Register study {index}",
            f"https://doi.org/10.5555/{index}",
            1999,
            900 - 10 * index,
            "Journal of Examples",
        )
        for index in range(8)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"meta": {"count": len(results)}, "results": results})

    report, _ = _ask(
        settings,
        handler,
        "The 1999 preprint that introduced the register transformer needs a citation: its "
        "identifier and subject classifications.",
    )
    assert report["status"] == "partial"
    assert len(report["rows"]) <= 3
    assert any("Name the title or author" in note for note in report["coverage"]["limitations"])


def test_an_author_and_year_match_without_title_words_says_so(settings):
    works = [
        _crossref("10.5555/shortest", "A short account of two graph problems", "Haugen", 1971),
        _crossref("10.5555/neighbour", "Notes on another subject", "Haugen", 1972),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 2}})

    report, _ = _ask(
        settings,
        handler,
        "The 1971 note in which Meret Haugen introduced her shortest-path routine appeared in "
        "a journal. Which journal was it, and what DOI belongs in the citation?",
    )
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.5555/shortest"
    assert any("shares no words" in note for note in report["coverage"]["limitations"]), report[
        "coverage"
    ]["limitations"]


@pytest.mark.parametrize("problem", ["missing", "duplicate", "title", "year", "tie", None])
async def test_citation_comparison_needs_every_paper_and_a_clear_winner(problem):
    from types import SimpleNamespace

    from pergamon.research import Record
    from pergamon.run import Pick

    def article(number, index):
        return Pick(
            index,
            Record(
                id=f"source-{index}:{number}",
                kind="publication",
                title=f"Volume {number}",
                identifiers={"MED" if index else "pmid": str(number)},
                facts={"pubdate": "1997 Jun", "published_at": "1997-06-01", "citedByCount": number},
            ),
        )

    a, b = article(502, 1), article(104, 1)
    results = [a, b]
    if problem == "missing":
        results.pop()
    elif problem == "duplicate":
        results[1] = a
    elif problem == "title":
        b.record.title = "Unrelated work"
    elif problem == "year":
        a.record.facts["published_at"] = "1995"
    elif problem == "tie":
        b.record.facts["citedByCount"] = 502

    class Lookup:
        remaining = 2
        request = SimpleNamespace(question="Which paper was most widely cited?")
        report = SimpleNamespace(
            sources=[
                SimpleNamespace(
                    call=SimpleNamespace(provider="pubmed"), page=SimpleNamespace(total=2)
                )
            ]
        )

        async def read(self, item, size, **kwargs):
            assert item.provider == "europepmc" and size == 2
            assert item.options["query"] == "SRC:MED AND (EXT_ID:104 OR EXT_ID:502)"
            return results

        def note(self, text):
            assert "502" in text and "104" in text

    row = await papers._classic(Lookup(), [article(104, 0), article(502, 0)], 1997)
    if problem:
        assert row is None
    else:
        assert row.key == "source-0:502"
        assert row.fields["europepmc_citedByCount"].source == 1
        assert row.links["europepmc"].status == "match"


@pytest.mark.parametrize("mutation", ["id", "year", "title", "unrelated", None])
def test_citation_rank_is_insufficient_to_establish_a_preprint_contribution(mutation):
    from pergamon.research import Record
    from pergamon.run import Pick

    route = papers.interpret(
        "The 1999 preprint that introduced the register transformer needs a citation: "
        "its preprint identifier and the subject classifications it was filed under."
    )
    assert isinstance(route, PaperRoute)
    record = Record(
        id="doc",
        title="New machines",
        kind="publication",
        identifiers={"arxiv": "http://arxiv.org/abs/9901.00001v2"},
        facts={"published_at": "1999-01-01", "summary": "We introduce a register transformer."},
    )
    indexed = Pick(0, record.model_copy(deep=True))
    if mutation == "id":
        record.identifiers["arxiv"] = "9901.00003"
    elif mutation == "year":
        record.facts["published_at"] = "2001-01-01"
    elif mutation == "title":
        record.title = "Different machines"
    elif mutation == "unrelated":
        record.facts["summary"] = "Prior work used a register transformer. We propose a change."
    assert papers._preprint_evidence(route, "9901.00001", indexed, Pick(1, record)) == (
        mutation is None
    )


def test_a_pubmed_month_and_year_receives_the_same_credit_as_a_full_date():
    from pergamon.research import Record
    from pergamon.run import Pick

    route = papers.interpret("Search for Brown’s 1988 paper and give its PMID.")
    assert isinstance(route, PaperRoute)
    dated = Record(
        id="one",
        kind="publication",
        title="Learning on networks",
        facts={"authors": ["Brown M"], "pubdate": "1988 Jun"},
    )
    year_only = Record(
        id="two",
        kind="publication",
        title="Effects of snow",
        facts={"authors": ["Brown J"], "published_at": "1988-01-01"},
    )
    terms = ["networks", "learning"]
    assert papers._admits(route, terms, Pick(0, dated)) > papers._admits(
        route, terms, Pick(0, year_only)
    )
