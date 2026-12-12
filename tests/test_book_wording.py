"""Descriptive book wording: narrative introductions, framing words and possessives."""

from __future__ import annotations

import asyncio

from pergamon.intents.holdings import HoldingsRoute, _described_title, collect, interpret
from pergamon.research import Record
from pergamon.run import Pick


def _route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


def _page(title: str, summary: str) -> Pick:
    return Pick(0, _record(f"reference:{title}", title, summary=summary))


class Search:
    """Answers the first catalog search and any follow-up reference lookup."""

    def __init__(self, catalog: list[Pick], pages: list[Pick]) -> None:
        self.catalog = catalog
        self.pages = pages
        self.remaining = 6
        self.notes: list[tuple[str, bool]] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [self.catalog]

    async def read(self, item: object, size: int = 10, **kwargs: object) -> list[Pick]:
        return self.pages

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def test_narrative_introduction_does_not_become_the_creator() -> None:
    route = _route(
        "There's a novel that braids together Marchetti's tidal charts and a hermit's "
        "letters. Which work identifier did the catalogue give it?"
    )
    assert route.creator == "Marchetti"
    # The possessive carries a topic here, so it is a clue and not an attribution.
    assert route.creator_strict is False
    assert "there" not in route.terms
    query = str(route.calls[0].options["query"]).casefold()
    assert "there" not in query.split()
    assert "braids" not in query and "together" not in query


def test_a_credited_author_survives_the_narrative_introduction() -> None:
    route = _route(
        "There's a novel about a lighthouse keeper, by Ilse Marchetti, that retells the "
        "letters found in the tower. What work identifier does the record carry?"
    )
    assert route.creator == "Ilse Marchetti" and route.creator_strict
    assert 'author:"Ilse Marchetti"' in str(route.calls[0].options["query"])
    # The credited name is carried by its own field, not repeated as a clue.
    assert "marchetti" not in route.terms


def test_contraction_stems_are_never_makers() -> None:
    for question in (
        "What's the work identifier for the monograph that brought crystallography to the "
        "dye trade?",
        "Here's a book that recounts the idea of zero-waste brewing in the craft industry.",
    ):
        assert _route(question).creator is None, question


def test_framing_words_do_not_crowd_out_the_describing_words() -> None:
    route = _route(
        "The monograph that brought the idea of punctuated equilibrium into palaeontology — "
        "I need the work identifier it carries and its full title as catalogued."
    )
    assert "brought" not in route.terms and "idea" not in route.terms
    assert {"punctuated", "equilibrium"} <= set(route.terms)
    query = str(route.calls[0].options["query"]).casefold()
    assert "brought" not in query and "idea" not in query


def test_possessive_topic_stays_a_clue_and_is_not_required_of_the_reference() -> None:
    route = _route(
        "There's a book that weaves Örsted's experiments with magnetism into the story of a "
        "foundry town. What work identifier and first publication year does the record show?"
    )
    assert route.creator == "Örsted" and route.creator_strict is False
    # A name the question only mentions is still a clue for the search.
    assert "orsted" in route.terms
    # The reference phrase never repeats the possessive's name, yet the catalog
    # record is still confirmable from the describing words alone.
    work = _page(
        "The Foundry Notebook",
        "The Foundry Notebook is a 1961 book about magnetism, experiments and a foundry town.",
    )
    run = Search([], [work])
    found = asyncio.run(_described_title(run, route))  # type: ignore[arg-type]
    assert found is not None and found[0] == "The Foundry Notebook"


def test_attributed_possessive_still_names_the_maker() -> None:
    route = _route(
        "Marchetti's novel about a shrinking island needs a catalogue record for its work "
        "identifier."
    )
    assert route.creator == "Marchetti" and route.creator_strict


def test_place_possessive_is_not_a_maker() -> None:
    route = _route(
        "Cleveland's collection holds a canvas of a mill town at dusk. What accession number "
        "does the record show?"
    )
    assert route.creator is None and route.collection == "art"


async def test_narrated_description_is_confirmed_by_the_catalog_record() -> None:
    route = _route(
        "There's a book that braids Örsted's experiments with magnetism into the story of a "
        "foundry town. Which work identifier and first publication year does the record show?"
    )
    catalog = Pick(
        1,
        _record(
            "openlibrary:OL9001W",
            "The Foundry Notebook",
            authors=["Ilse Marchetti"],
            first_publish_year=1961,
            edition_count=4,
        ),
    )
    page = _page(
        "The Foundry Notebook",
        "The Foundry Notebook is a 1961 book by Ilse Marchetti about magnetism and the "
        "experiments of a foundry town.",
    )
    run = Search([catalog], [page])
    rows = await collect(run, route)
    assert len(rows) == 1
    row = rows[0]
    assert row.key == "openlibrary:OL9001W"
    assert row.fields["first_publish_year"].value == 1961
    assert row.conflicts == {}
    assert any("agree" in message for message, _ in run.notes)


async def test_disputed_year_keeps_the_conflict_and_the_catalog_date() -> None:
    route = _route(
        "There's a book that recounts the idea of zero-waste brewing in the craft trade. "
        "Which work identifier and first publication year does the record show?"
    )
    catalog = Pick(
        1,
        _record(
            "openlibrary:OL9002W",
            "The Closed Loop Brewhouse",
            authors=["Ilse Marchetti"],
            first_publish_year=1974,
            edition_count=2,
        ),
    )
    page = _page(
        "The Closed Loop Brewhouse",
        "The Closed Loop Brewhouse is a 1972 book by Ilse Marchetti about brewing and waste "
        "in the craft trade.",
    )
    run = Search([catalog], [page])
    rows = await collect(run, route)
    assert len(rows) == 1
    row = rows[0]
    # The catalog value is reported as it stands; the disagreement is explicit.
    assert row.fields["first_publish_year"].value == 1974
    assert [cell.record_id for cell in row.conflicts["first_publish_year"]] == [
        "openlibrary:OL9002W",
        "reference:The Closed Loop Brewhouse",
    ]
    assert any("differs" in message for message, _ in run.notes)


async def test_attributed_creator_must_still_appear_on_the_reference_page() -> None:
    route = _route(
        "Marchetti's 1978 novel about a shrinking island needs a catalogue record for its "
        "work identifier."
    )
    assert route.creator == "Marchetti" and route.creator_strict and route.year == 1978
    wrong = _page(
        "Tidal Index",
        "Tidal Index is a 1978 novel about a shrinking island by Ilse Merchetti.",
    )
    assert await _described_title(Search([], [wrong]), route) is None  # type: ignore[arg-type]
    right = _page(
        "The Salt Almanac",
        "The Salt Almanac is a 1978 novel about a shrinking island by Ilse Marchetti.",
    )
    found = await _described_title(Search([], [right]), route)  # type: ignore[arg-type]
    assert found is not None and found[0] == "The Salt Almanac"


async def test_a_shared_author_is_only_one_clue_between_books():
    route = _route(
        "Ilse Marchetti's argument for workers' rights and education needs a catalogue record. "
        "What work identifier and title does the record give?"
    )
    related = _page(
        "On the Education of Daughters",
        "On the Education of Daughters is a book by Ilse Marchetti about education in Europe.",
    )
    sought = _page(
        "The Rights of Workers",
        "The Rights of Workers is a 1911 book by Ilse Marchetti on the rights of workers.",
    )
    found = await _described_title(Search([], [related, sought]), route)
    assert found and found[0] == sought.record.title
