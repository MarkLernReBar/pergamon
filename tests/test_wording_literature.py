"""Question wording for described preprints and described books, on invented records."""

from __future__ import annotations

import asyncio

import pytest

from pergamon import papers
from pergamon.intents.holdings import (
    HoldingsRoute,
    _described_title,
    _first_sentence,
    collect,
    interpret,
)
from pergamon.papers import PaperRoute
from pergamon.research import Record
from pergamon.run import Pick


def _paper_route(question: str) -> PaperRoute:
    route = papers.interpret(question)
    assert isinstance(route, PaperRoute), question
    return route


@pytest.mark.parametrize(
    "question",
    (
        "Which preprint identifier belongs to the 2014 paper that first presented the "
        "latent lattice architecture, and under which subject classifications was it filed?",
        "Give the preprint identifier of the 2014 paper that first proposed the latent lattice "
        "architecture, plus the classifications it carries.",
        "Which preprint, from 2014, first described the latent lattice architecture and how was "
        "it classified?",
    ),
)
def test_claim_and_request_wording_is_not_a_clue_about_the_contribution(question: str) -> None:
    route = _paper_route(question)
    assert route.identify == "contribution" and route.year == 2014
    query = str(route.calls[0].options["query"]).split()
    assert query == ["latent", "lattice", "architecture"]


def test_an_abstract_that_proposes_the_contribution_confirms_a_presented_one() -> None:
    route = _paper_route(
        "Which preprint identifier belongs to the 2014 paper that first presented the "
        "latent lattice architecture, and under which subject classifications was it filed?"
    )
    record = Record(
        id="doc",
        title="Lattices without recurrence",
        kind="publication",
        identifiers={"arxiv": "http://arxiv.org/abs/1401.00002v1"},
        facts={
            "published_at": "2014-01-03",
            "summary": "We propose a new network architecture, the latent lattice.",
        },
    )
    indexed = Pick(0, record.model_copy(deep=True))
    assert papers._preprint_evidence(route, "1401.00002", indexed, Pick(1, record))
    record.facts["summary"] = "Earlier work on the latent lattice architecture. We study it."
    assert not papers._preprint_evidence(route, "1401.00002", indexed, Pick(1, record))


def _book_route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


def _page(title: str, summary: str) -> Pick:
    return Pick(0, _record(f"reference:{title}", title, summary=summary))


class Run:
    """Answers each encyclopedia search in turn and then the catalog title lookup."""

    def __init__(self, searches: list[list[Pick]], catalog: list[Pick]) -> None:
        self.searches = list(searches)
        self.catalog = catalog
        self.queries: list[str] = []
        self.remaining = 6
        self.notes: list[tuple[str, bool]] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [self.catalog]

    async def read(self, item: object, size: int = 10, **kwargs: object) -> list[Pick]:
        self.queries.append(str(item.options["query"]))  # type: ignore[attr-defined]
        self.remaining -= 1
        return self.searches.pop(0) if self.searches else []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


_QUESTION = (
    "For my catalogue I'm entering Ilse Marchetti's novel about a courier posted to a moon "
    "whose people have no fixed gender. Which work identifier does it have, and what year "
    "does the record list for its first appearance?"
)
_LEAD = (
    "The Salt Ledger is a novel by Ilse Marchetti, published in 1974. A courier posted to "
    "a moon meets people who keep no fixed gender."
)


def _catalog() -> list[Pick]:
    return [
        Pick(
            1,
            _record(
                "openlibrary:OL7W",
                "The Salt Ledger",
                authors=["Ilse Marchetti"],
                first_publish_year=1974,
                edition_count=12,
            ),
        )
    ]


def test_the_next_clues_are_tried_when_the_leading_clues_share_no_page() -> None:
    route = _book_route(_QUESTION)
    run = Run([[], [_page("The Salt Ledger", _LEAD)]], _catalog())
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["openlibrary:OL7W"]
    assert len(run.queries) == 2 and run.queries[0] != run.queries[1]
    assert all(query.startswith("marchetti ") for query in run.queries)


def test_a_successful_first_search_does_not_spend_a_second_call() -> None:
    route = _book_route(_QUESTION)
    run = Run([[_page("The Salt Ledger", _LEAD)]], _catalog())
    assert asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert len(run.queries) == 1


def test_no_page_after_both_searches_leaves_the_answer_unresolved() -> None:
    route = _book_route(_QUESTION)
    run = Run([[], []], _catalog())
    assert asyncio.run(_described_title(run, route)) is None  # type: ignore[arg-type]
    assert len(run.queries) == 2


def test_the_second_search_respects_the_call_budget() -> None:
    route = _book_route(_QUESTION)
    run = Run([[]], _catalog())
    run.remaining = 1

    async def go() -> object:
        found = await _described_title(run, route)  # type: ignore[arg-type]
        return found

    assert asyncio.run(go()) is None
    assert len(run.queries) == 1


def test_a_page_about_another_creator_is_not_accepted_on_the_second_search() -> None:
    route = _book_route(_QUESTION)
    other = _page(
        "Salt Road",
        "Salt Road is a novel by Jun Okafor about a courier on a moon of people with no gender.",
    )
    run = Run([[], [other]], _catalog())
    assert asyncio.run(_described_title(run, route)) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "expected"),
    (
        (
            "Field Notes (1962; 2nd ed. 1970; 3rd ed. 1996) is a book by Thomas S. Kuhn. It sold.",
            "Field Notes (1962; 2nd ed. 1970; 3rd ed. 1996) is a book by Thomas S. Kuhn.",
        ),
        ("Dune is a novel. It sold.", "Dune is a novel."),
        ("Volume 2. Vol. 3 follows. Then more.", "Volume 2."),
        ("It was Dr. Hale's novel. Next.", "It was Dr. Hale's novel."),
    ),
)
def test_an_abbreviation_or_initial_does_not_end_the_lead_sentence(
    text: str, expected: str
) -> None:
    assert _first_sentence(text) == expected


def test_a_lead_listing_editions_still_confirms_the_described_work() -> None:
    route = _book_route(
        "The monograph that brought tidal harmonics into the history of navigation: what work "
        "identifier does it have, and what's its full catalogued title?"
    )
    lead = (
        "Tides and Charts (1931; 2nd ed. 1948; 3rd ed. 1972) is a book about the history of "
        "navigation by the hydrographer Pia Lindqvist. It brought tidal harmonics to chart makers."
    )
    catalog = [
        Pick(
            1,
            _record(
                "openlibrary:OL9W",
                "Tides and charts",
                authors=["Pia Lindqvist"],
                first_publish_year=1931,
                edition_count=9,
            ),
        )
    ]
    run = Run([[_page("Tides and Charts", lead)]], catalog)
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["openlibrary:OL9W"]
    assert not rows[0].gaps and not rows[0].conflicts
