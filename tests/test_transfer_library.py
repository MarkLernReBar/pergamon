"""Unfamiliar scholarly questions, on invented records, through the real question pipeline.

Every case invents its works, so the assertions test how a work is identified (the
evidence required, and what is refused) rather than recall of any real publication.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon import papers
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.papers import PaperRoute

Handler = Callable[[httpx.Request], httpx.Response]


def _route(question: str) -> PaperRoute:
    route = papers.interpret(question)
    assert isinstance(route, PaperRoute), question
    return route


def _crossref(
    doi: str,
    title: str,
    family: str,
    year: int,
    *,
    venue: str,
    abstract: str | None = None,
) -> dict[str, Any]:
    work: dict[str, Any] = {
        "DOI": doi,
        "title": [title],
        "author": [{"given": "Rowan", "family": family}],
        "container-title": [venue],
        "issued": {"date-parts": [[year, 6]]},
        "published": {"date-parts": [[year, 6]]},
        "page": "100-110",
        "type": "journal-article",
        "URL": "https://doi.org/" + doi,
    }
    if abstract:
        work["abstract"] = f"<jats:p>{abstract}</jats:p>"
    return work


def _openalex(identifier: str, title: str, doi: str, year: int, venue: str) -> dict[str, Any]:
    return {
        "id": "https://openalex.org/" + identifier,
        "doi": "https://doi.org/" + doi,
        "display_name": title,
        "publication_year": year,
        "type": "article",
        "primary_location": {"source": {"display_name": venue}},
        "authorships": [{"author": {"display_name": "R. Author"}}],
        "cited_by_count": 800,
        "publication_date": f"{year}-06-01",
    }


def _entry(identifier: str, title: str, summary: str, published: str, author: str) -> str:
    return (
        "<entry>"
        f"<id>http://arxiv.org/abs/{identifier}</id><title>{title}</title>"
        f"<summary>{summary}</summary><published>{published}</published>"
        f"<updated>{published}</updated><author><name>{author}</name></author>"
        "<category term='hep-th'/>"
        "<arxiv:primary_category xmlns:arxiv='http://arxiv.org/schemas/atom' term='hep-th'/>"
        "</entry>"
    )


def _feed(*entries: str) -> str:
    return (
        "<feed xmlns='http://www.w3.org/2005/Atom' "
        "xmlns:opensearch='http://a9.com/-/spec/opensearch/1.1/'>"
        f"<opensearch:totalResults>{len(entries)}</opensearch:totalResults>"
        + "".join(entries)
        + "</feed>"
    )


def _ask(settings: Settings, handler: Handler, question: str) -> tuple[dict[str, Any], list[str]]:
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host + request.url.path)
        return handler(request)

    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(record), resolve_dns=False)
    with TestClient(app) as api:
        response = api.post("/v1/ask", json={"question": question, "fresh": True})
        return response.raise_for_status().json(), seen


def _query(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.url.query.decode())


# --- Wording that names a work ------------------------------------------------------------


def test_a_family_name_that_is_also_a_common_word_follows_a_given_name() -> None:
    assert _route("Which 2011 preprint by Mei He and colleagues studied tidal energy?").authors == [
        "He"
    ]
    # A sentence end is not a name: "Smith." closes the clause and "The" opens the next.
    sentence = papers.interpret("Find the 2011 paper by Smith. The preprint concerns tides.")
    assert isinstance(sentence, PaperRoute)
    assert "The" not in sentence.authors


def test_an_arxiv_subject_class_marks_a_preprint_and_is_not_a_search_word() -> None:
    route = _route(
        "Which 2003 astro-ph paper reported a faint stellar stream around a dwarf galaxy?"
    )
    assert route.preprint and route.category == "astro-ph"
    assert route.identify == "contribution"
    assert "astro" not in route.clues and "ph" not in route.clues
    assert "stellar" in route.clues and "stream" in route.clues


def test_a_class_with_a_dot_is_read_but_ordinary_dotted_words_are_not() -> None:
    assert _route(
        "Name the 2019 cs.LG preprint that proposed sparse tokens for graph tasks"
    ).category
    plain = papers.interpret("Find the 2019 paper on math.com style editors and cite it")
    assert plain is None or plain.category is None


def test_a_month_next_to_the_year_narrows_the_preprint_search() -> None:
    route = _route(
        "Which October 2012 arXiv paper by Lena Ortiz introduced a sparse tensor sketch?"
    )
    assert route.month == 10 and route.calls[0].provider == "arxiv"
    query = str(route.calls[0].options["query"])
    assert "submittedDate:[201210010000 TO 201210312359]" in query


def test_a_span_of_years_is_a_search_not_one_work() -> None:
    assert (
        papers.interpret("Which preprints between 2010 and 2012 described a sparse tensor sketch?")
        is None
    )


# --- A journal named in place of an author -----------------------------------------------------


def test_a_journal_before_the_work_noun_is_not_required_to_be_an_author(settings: Settings) -> None:
    works = [
        _crossref("10.5555/a", "The Fate of Shared Wells", "Calloway", 1971, venue="Nature"),
        _crossref("10.5555/b", "Shared Wells Revisited", "Imura", 1971, venue="Lancet"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 2}})

    report, _ = _ask(
        settings,
        handler,
        'Find the 1971 Nature essay titled "The Fate of Shared Wells" and tell me who wrote it.',
    )
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["title"]["value"] == "The Fate of Shared Wells"
    assert row["fields"]["authors"]["value"] == ["Rowan Calloway"]


def test_a_named_author_who_did_not_write_the_work_still_rejects_it(settings: Settings) -> None:
    works = [_crossref("10.5555/c", "Shared Wells Revisited", "Imura", 1971, venue="Lancet")]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": works, "total-results": 1}})

    report, _ = _ask(
        settings,
        handler,
        "Find Calloway's 1971 paper 'Shared Wells Revisited' and its DOI.",
    )
    assert report["status"] != "complete"
    assert not any(
        r["fields"].get("title", {}).get("confidence") != "candidate" for r in report["rows"]
    )


# --- A journal article known only by what it says -----------------------------------------------

ABSTRACT = (
    "We propose a pairwise ranking of lighthouse beacons that counts the longest chain of "
    "keepers whose logs each exceed that length."
)


def _journal_handler(
    *, rival_abstract: str | None, venue: str = "Proceedings of the Coastal Academy of Sciences"
) -> Handler:
    right = _crossref(
        "10.5555/right", "A beacon ranking", "Varga", 2006, venue=venue, abstract=ABSTRACT
    )
    rival = _crossref(
        "10.5555/rival",
        "Another beacon study",
        "Okoye",
        2006,
        venue="Journal of Beacons",
        abstract=rival_abstract,
    )
    index = [
        _openalex("W1", "A beacon ranking", "10.5555/right", 2006, venue),
        _openalex("W2", "Another beacon study", "10.5555/rival", 2006, "Journal of Beacons"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"meta": {"count": 2}, "results": index})
        if request.url.path.endswith("/10.5555/right"):
            return httpx.Response(200, json={"message": right})
        if request.url.path.endswith("/10.5555/rival"):
            return httpx.Response(200, json={"message": rival})
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    return handler


QUESTION = (
    "Which 2006 CASC paper proposed ranking lighthouse beacons by the longest chain of keepers "
    "whose logs each exceed that length, and who wrote it?"
)


def test_a_described_journal_article_is_read_from_its_abstract_and_venue(
    settings: Settings,
) -> None:
    report, requests = _ask(settings, _journal_handler(rival_abstract=None), QUESTION)
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["title"]["value"] == "A beacon ranking"
    assert row["fields"]["authors"]["value"] == ["Rowan Varga"]
    assert any(path.startswith("api.openalex.org") for path in requests)
    assert any(
        "no other work in that year came close" in n for n in report["coverage"]["limitations"]
    )


def test_two_works_that_both_fit_the_description_stay_candidates(settings: Settings) -> None:
    report, _ = _ask(
        settings, _journal_handler(rival_abstract=ABSTRACT, venue="Beacon Letters"), QUESTION
    )
    assert report["status"] == "partial"
    assert 1 < len(report["rows"]) <= 3
    assert all(r["fields"]["title"]["confidence"] == "candidate" for r in report["rows"])


def test_a_description_with_no_matching_work_is_not_answered(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"meta": {"count": 0}, "results": []})
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    report, _ = _ask(settings, handler, QUESTION)
    assert report["status"] == "empty" and report["rows"] == []


def test_the_initials_of_a_title_name_its_journal() -> None:
    from pergamon.research import Record
    from pergamon.run import Pick

    record = Record(
        id="x", kind="publication", title="t", facts={"venue": "Proceedings of the Coastal Academy"}
    )
    pick = Pick(0, record)
    assert papers._names_venue("PCA", pick)
    assert papers._names_venue("Coastal", pick)
    assert not papers._names_venue("PAN", pick)


# --- A preprint known only by what it says ---------------------------------------------------


PREPRINT_QUESTION = (
    "Which 2008 hep-th preprint showed that quantum chains of knotted strings obey a hidden "
    "duality, and who is its author?"
)
MATCHING = (
    "We show that quantum chains of knotted strings obey a hidden duality between two "
    "coupling regimes."
)


def _arxiv_handler(entries: list[str]) -> Handler:
    seen: dict[str, dict[str, list[str]]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            seen["arxiv"] = _query(request)
            return httpx.Response(200, text=_feed(*entries))
        return httpx.Response(200, json={"meta": {"count": 0}, "results": []})

    handler.seen = seen  # type: ignore[attr-defined]
    return handler


def test_a_described_preprint_is_read_from_the_server_and_its_abstract(settings: Settings) -> None:
    handler = _arxiv_handler(
        [
            _entry(
                "0801.0001v2",
                "Hidden duality in knotted chains",
                MATCHING,
                "2008-01-04T00:00:00Z",
                "Ida Marek",
            ),
            _entry(
                "0801.0002v1",
                "A survey of strings",
                "A review of unrelated string models.",
                "2008-02-04T00:00:00Z",
                "Tom Lowe",
            ),
        ]
    )
    report, _ = _ask(settings, handler, PREPRINT_QUESTION)
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["title"]["value"] == "Hidden duality in knotted chains"
    assert row["fields"]["authors"]["value"] == ["Ida Marek"]
    query = handler.seen["arxiv"]["search_query"][0]  # type: ignore[attr-defined]
    assert "cat:hep-th" in query and "submittedDate:[200801010000 TO 200812312359]" in query


def test_preprints_that_fit_equally_are_not_named_as_one_answer(settings: Settings) -> None:
    handler = _arxiv_handler(
        [
            _entry(
                "0801.0001v1", "Duality in chains", MATCHING, "2008-01-04T00:00:00Z", "Ida Marek"
            ),
            _entry(
                "0801.0003v1", "Chains and duality", MATCHING, "2008-03-04T00:00:00Z", "Noor Fenn"
            ),
        ]
    )
    report, _ = _ask(settings, handler, PREPRINT_QUESTION)
    assert report["status"] == "partial"
    assert all(r["fields"]["title"]["confidence"] == "candidate" for r in report["rows"])
    assert any("Name the title or an author" in n for n in report["coverage"]["limitations"])


def test_a_keyword_alone_does_not_identify_a_preprint(settings: Settings) -> None:
    thin = _entry(
        "0801.0004v1", "Chains", "A note on strings.", "2008-01-04T00:00:00Z", "Ida Marek"
    )
    report, _ = _ask(settings, _arxiv_handler([thin]), PREPRINT_QUESTION)
    assert report["status"] != "complete"
    assert not any(r["fields"]["title"]["confidence"] != "candidate" for r in report["rows"])


def test_a_named_author_must_appear_among_the_preprints_authors(settings: Settings) -> None:
    handler = _arxiv_handler(
        [_entry("0801.0001v1", "Hidden duality", MATCHING, "2008-01-04T00:00:00Z", "Ida Marek")]
    )
    report, _ = _ask(
        settings,
        handler,
        "Which 2008 hep-th preprint by Noor Fenn showed that quantum chains of knotted strings "
        "obey a hidden duality?",
    )
    assert report["rows"] == []


def test_a_quoted_preprint_title_is_searched_on_the_preprint_server(settings: Settings) -> None:
    handler = _arxiv_handler(
        [
            _entry(
                "1301.0009v1",
                "Sparse Tensor Sketches",
                "We sketch tensors.",
                "2013-01-04T00:00:00Z",
                "Ida Marek",
            )
        ]
    )
    report, _ = _ask(
        settings,
        handler,
        'Find the 2013 arXiv preprint titled "Sparse Tensor Sketches" and tell me who wrote it.',
    )
    assert report["status"] == "complete"
    query = handler.seen["arxiv"]["search_query"][0]  # type: ignore[attr-defined]
    assert 'ti:"Sparse Tensor Sketches"' in query


def test_a_preprint_missing_from_the_server_falls_back_to_the_register(settings: Settings) -> None:
    posted = _crossref("10.5555/posted", "Sparse Tensor Sketches", "Marek", 2013, venue="SSRN")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=_feed())
        return httpx.Response(200, json={"message": {"items": [posted], "total-results": 1}})

    report, requests = _ask(
        settings,
        handler,
        'Find the 2013 preprint titled "Sparse Tensor Sketches" and give its DOI.',
    )
    assert report["status"] == "complete"
    assert report["rows"][0]["fields"]["identifiers"]["value"]["doi"] == "10.5555/posted"
    assert requests[0].startswith("export.arxiv.org")


def test_a_datacite_request_answers_with_the_registration_of_the_preprint(
    settings: Settings,
) -> None:
    summary = "We introduce knotted-chain embeddings that capture hidden dualities."
    identifier = "1503.00077"
    registration = {
        "data": {
            "id": "10.48550/arxiv." + identifier,
            "type": "dois",
            "attributes": {
                "doi": "10.48550/arxiv." + identifier,
                "titles": [{"title": "Knotted chain embeddings"}],
                "creators": [{"name": "Marek, Ida", "givenName": "Ida", "familyName": "Marek"}],
                "publicationYear": 2015,
                "publisher": "arXiv",
                "url": "https://arxiv.org/abs/" + identifier,
            },
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            return httpx.Response(
                200,
                text=_feed(
                    _entry(
                        identifier + "v1",
                        "Knotted chain embeddings",
                        summary,
                        "2015-03-04T00:00:00Z",
                        "Ida Marek",
                    )
                ),
            )
        assert request.url.host == "api.datacite.org"
        return httpx.Response(200, json=registration)

    report, _ = _ask(
        settings,
        handler,
        "Which DataCite DOI is registered for the 2015 preprint on knotted chain embeddings "
        "capturing hidden dualities by Ida Marek and colleagues?",
    )
    assert report["status"] == "complete"
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["doi"] == "10.48550/arxiv." + identifier
    assert row["links"]["arxiv"]["status"] == "match"


@pytest.mark.parametrize(
    "question",
    (
        "Which journal article proposed a ranking of lighthouse beacons?",
        "Who wrote the paper on tides?",
    ),
)
def test_a_description_without_a_year_is_left_to_the_other_rules(question: str) -> None:
    assert papers.interpret(question) is None
