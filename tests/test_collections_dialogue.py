"""Dialogue-level regression cases for described books and museum objects.

Long, context-rich questions describe a work instead of naming it.  These cases
pin the mechanisms that keep such a question answerable from publisher records:
clue extraction, attribution confidence, encyclopedia corroboration of a proposed
title, and refusal when publisher evidence does not confirm it.
"""

from __future__ import annotations

import asyncio

import pytest

from pergamon.intents import Route, call
from pergamon.intents.holdings import (
    HoldingsRoute,
    _content_terms,
    _creator_facts,
    _described_title,
    _eligible,
    _row,
    _select,
    collect,
    interpret,
)
from pergamon.research import Record
from pergamon.run import Pick


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


def _pick(identifier: str, title: str, **facts: object) -> Pick:
    return Pick(0, _record(identifier, title, **facts))


class Stub:
    """A scripted run: each read consumes the first matching query fragment."""

    def __init__(self, script: list[tuple[str, list[Pick]]], remaining: int = 12) -> None:
        self.script = script
        self.remaining = remaining
        self.notes: list[tuple[str, bool]] = []
        self.queries: list[tuple[str, str, str]] = []

    def _take(self, provider: str, query: str) -> list[Pick]:
        for index, (fragment, picks) in enumerate(self.script):
            if provider != fragment.split(":", 1)[0]:
                continue
            if ":" in fragment and fragment.split(":", 1)[1].casefold() not in query.casefold():
                continue
            self.script.pop(index)
            self.remaining = max(0, self.remaining - 1)
            return picks
        self.remaining = max(0, self.remaining - 1)
        return []

    def _record(self, item: object) -> None:
        options = getattr(item, "options", {})
        self.queries.append(
            (
                str(getattr(item, "provider", "")),
                str(getattr(item, "capability", "")),
                str(options.get("query") or ""),
            )
        )

    async def read(self, item: object, size: int = 10, **kwargs: object) -> list[Pick]:
        self._record(item)
        return self._take(str(item.provider), str(item.options.get("query") or ""))

    async def read_many(self, items: list[object], size: int, **kwargs: object) -> list[list[Pick]]:
        groups: list[list[Pick]] = []
        for item in items:
            self._record(item)
            groups.append(self._take(str(item.provider), str(item.options.get("query") or "")))
        return groups

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def _work_page(title: str, lead: str, identifier: str | None = None) -> Pick:
    return _pick(identifier or "wikipedia:" + title, title, summary=lead)


def test_long_question_keeps_the_named_creator_and_drops_framing_words() -> None:
    route = interpret(
        "For a bibliography I am assembling, the novel by Nora K. Jansen about a lighthouse "
        "keeper on a shrinking island needs a record. Which work identifier does it carry, "
        "and what first-publication year does the catalogue give?"
    )
    assert isinstance(route, HoldingsRoute) and route.collection == "book"
    assert route.creator == "Nora K Jansen" and route.creator_strict
    query = str(route.calls[0].options["query"])
    assert 'author:"Nora K Jansen"' in query
    for word in ("bibliography", "record", "identifier", "publication"):
        assert word not in query.casefold()


def test_topic_possessive_is_a_clue_not_an_attribution() -> None:
    route = interpret(
        "A book that braids Weaver's loom diagrams with Fell's coastal maps and Orme's songs "
        "is on my shelf. What catalogue work identifier does it carry?"
    )
    assert isinstance(route, HoldingsRoute) and route.collection == "book"
    assert route.creator == "Weaver" and not route.creator_strict
    assert "author:" not in str(route.calls[0].options["query"])


def test_record_request_plus_possessive_routes_without_a_book_noun() -> None:
    route = interpret(
        "Hollis's argument for public libraries needs a catalogue record in my reading list. "
        "What work identifier does it have, and what exact title does the record use?"
    )
    assert isinstance(route, HoldingsRoute) and route.collection == "book"
    assert route.creator == "Hollis" and not route.creator_strict


def test_music_in_a_book_description_does_not_change_the_domain() -> None:
    route = interpret(
        "A book that pairs Weaver's diagrams with Fell's maps and Orme's songs is being "
        "catalogued. What work identifier does the catalogue assign it?"
    )
    assert isinstance(route, HoldingsRoute) and route.collection == "book"


@pytest.mark.parametrize(
    "question, museum",
    (
        (
            "In the Chicago collection there is a 1904 painting of a harbour at dawn. "
            "What object identifier does the museum use?",
            "artic",
        ),
        (
            "The Cleveland collection holds a baroque canvas of a hermit reading by candlelight. "
            "What accession number does it carry?",
            "clevelandart",
        ),
    ),
)
def test_a_supported_city_collection_is_a_museum_signal(question: str, museum: str) -> None:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute) and route.collection == "art"
    assert route.museum == museum
    assert [item.provider for item in route.calls] == [museum]


def test_two_named_museums_ask_the_reader_to_choose() -> None:
    route = interpret(
        "A painting of a harbour appears in both the Art Institute of Chicago and the "
        "Cleveland Museum of Art records. Which object identifier is the right one?"
    )
    assert isinstance(route, Route) and not isinstance(route, HoldingsRoute)
    assert route.clarify and not route.calls


def test_accession_number_without_geography_still_asks_which_museum() -> None:
    route = interpret("What medium is recorded for the canvas with accession number 1991.42?")
    assert isinstance(route, Route) and not isinstance(route, HoldingsRoute)
    assert route.clarify


@pytest.mark.parametrize(
    "question",
    (
        "What are the opening hours of the Art Institute of Chicago?",
        "Where can I buy a print of a Chicago street scene?",
        "How many novels did Nora K. Jansen publish?",
        "Find paintings by Monet at the Cleveland Museum of Art.",
    ),
)
def test_unanswerable_or_commercial_art_questions_are_left_alone(question: str) -> None:
    assert interpret(question) is None


def test_clues_exclude_framing_words_and_split_compounds() -> None:
    terms = _content_terms(
        "I'm cataloguing the 1904 painting of a rain-slicked harbour at dawn for a record; "
        "what exact identifier and medium does the catalogue give?",
        None,
        None,
        1904,
    )
    assert "cataloguing" not in terms and "record" not in terms and "medium" not in terms
    assert "identifier" not in terms
    assert "rain" in terms or "slicked" in terms
    assert all(" " not in term for term in terms)


def test_possessive_before_a_work_noun_is_an_attribution() -> None:
    assert _creator_facts("Orme's painting of a harbour hangs in the Chicago collection.") == (
        "Orme",
        True,
    )
    assert _creator_facts("Orme's diagrams of tidal pools appear in the book.") == ("Orme", False)
    assert _creator_facts("The canvas by Orme hangs in a Chicago gallery.") == ("Orme", True)


def test_a_soft_creator_does_not_outvote_the_publisher_field() -> None:
    pick = _pick("openlibrary:OL1W", "A Book of Tides", authors=["Ilse Marchetti"], year=1978)
    soft = HoldingsRoute(
        collection="book",
        title="A Book of Tides",
        creator="Orme",
        calls=[call("openlibrary", "books.search", query="A Book of Tides")],
    )
    soft.creator_strict = False
    assert _eligible(pick, soft, ())
    strict = soft.model_copy(update={"creator_strict": True})
    assert not _eligible(pick, strict, ())


def test_duplicate_titles_prefer_the_attributed_and_earliest_record() -> None:
    route = HoldingsRoute(
        collection="book",
        title="A Book of Tides",
        calls=[call("openlibrary", "books.search", query="A Book of Tides")],
    )
    thin = _pick("openlibrary:OL9W", "A Book of Tides")
    later = _pick(
        "openlibrary:OL8W", "A Book of Tides", authors=["Ilse Marchetti"], first_publish_year=2011
    )
    first = _pick(
        "openlibrary:OL7W", "A Book of Tides", authors=["Ilse Marchetti"], first_publish_year=1978
    )
    assert _select([thin, later, first], route, ()) is first
    assert _select([first, later, thin], route, ()) is first


def test_described_title_ignores_a_biography_page_with_more_clue_words() -> None:
    route = interpret(
        "A book that pairs a hermit's tidal charts with a lighthouse keeper's letters is on my "
        "reading list. What work identifier does the catalogue assign it?"
    )
    assert isinstance(route, HoldingsRoute)
    biography = _work_page(
        "Ilse Marchetti",
        "Ilse Marchetti was a Dutch writer of tidal charts and lighthouse keeper letters, "
        "whose hermit characters appear in many novels about tidal charts.",
    )
    work = _work_page(
        "The Salt Almanac",
        "The Salt Almanac is a 1978 book by Ilse Marchetti pairing a hermit's tidal charts "
        "with a lighthouse keeper's letters.",
    )
    run = Stub([("wikipedia:", [biography, work])])
    found = asyncio.run(_described_title(run, route))  # type: ignore[arg-type]
    assert found is not None and found[0] == "The Salt Almanac"


def test_described_title_refuses_an_ambiguous_description() -> None:
    route = interpret(
        "A novel about a lighthouse keeper and a hermit who trade letters is on my shelf. "
        "What work identifier does the catalogue give it?"
    )
    assert isinstance(route, HoldingsRoute)
    one = _work_page(
        "The Salt Almanac",
        "The Salt Almanac is a novel about a lighthouse keeper and a hermit who trade letters.",
    )
    other = _work_page(
        "Letters from the Reef",
        "Letters from the Reef is a novel about a lighthouse keeper and a hermit "
        "who trade letters.",
    )
    run = Stub([("wikipedia:", [one, other])])
    assert asyncio.run(_described_title(run, route)) is None  # type: ignore[arg-type]
    assert any("several works" in message for message, _ in run.notes)


def test_described_title_accepts_the_only_credited_work_page() -> None:
    route = interpret(
        "Marchetti's novel about a shrinking island is being catalogued. What work identifier "
        "does the record carry?"
    )
    assert isinstance(route, HoldingsRoute) and route.creator == "Marchetti"
    listed = _work_page("Tidal Index", "Tidal Index is a bibliography of coastal place names.")
    work = _work_page(
        "The Salt Almanac",
        "The Salt Almanac is a 1978 novel by Ilse Marchetti.",
    )
    run = Stub([("wikipedia:", [listed, work])])
    found = asyncio.run(_described_title(run, route))  # type: ignore[arg-type]
    assert found is not None and found[0] == "The Salt Almanac"


def test_corroborated_collect_cites_the_publisher_record() -> None:
    route = interpret(
        "A novel about a lighthouse keeper and a hermit who trade letters is on my shelf. "
        "What work identifier does it carry, and what first-publication year does the record show?"
    )
    assert isinstance(route, HoldingsRoute)
    page = _work_page(
        "The Salt Almanac",
        "The Salt Almanac is a novel about a lighthouse keeper and a hermit who trade letters.",
    )
    publisher = Pick(
        0,
        Record(
            id="openlibrary:OL42W",
            kind="document",
            title="The Salt Almanac",
            identifiers={"openlibrary_work": "OL42W"},
            facts={"authors": ["Ilse Marchetti"], "first_publish_year": 1978},
        ),
    )
    run = Stub([("openlibrary:", []), ("wikipedia:", [page]), ("openlibrary:", [publisher])])
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert len(rows) == 1
    row = rows[0]
    assert row.key == "openlibrary:OL42W"
    assert row.fields["title"].value == "The Salt Almanac"
    assert row.fields["first_publish_year"].value == 1978
    assert row.fields["authors"].value == ["Ilse Marchetti"]
    assert row.fields["identifiers"].value == {"openlibrary_work": "OL42W"}
    assert row.fields["reference_title"].record_id.startswith("wikipedia:")


def test_unconfirmed_description_reports_a_gap_instead_of_a_row() -> None:
    route = interpret(
        "A novel about a lighthouse keeper and a hermit who trade letters is on my shelf. "
        "What work identifier does it carry?"
    )
    assert isinstance(route, HoldingsRoute)
    page = _work_page(
        "The Salt Almanac",
        "The Salt Almanac is a novel about a lighthouse keeper and a hermit who trade letters.",
    )
    unrelated = _pick("openlibrary:OL77W", "Coastal Place Names", authors=["Someone Else"])
    run = Stub([("openlibrary:", []), ("wikipedia:", [page]), ("openlibrary:", [unrelated])])
    assert asyncio.run(collect(run, route)) == []  # type: ignore[arg-type]
    assert any(incomplete for _, incomplete in run.notes)


def test_no_corroboration_is_attempted_without_clues_or_budget() -> None:
    bare = HoldingsRoute(collection="book", calls=[call("openlibrary", "books.search", query="x")])
    assert asyncio.run(_described_title(Stub([]), bare)) is None  # type: ignore[arg-type]
    route = interpret(
        "A novel about a lighthouse keeper and a hermit who trade letters is on my shelf."
    )
    assert isinstance(route, HoldingsRoute)
    starved = Stub([("wikipedia:", [])], remaining=0)
    assert asyncio.run(_described_title(starved, route)) is None  # type: ignore[arg-type]
    assert not starved.queries


def test_publisher_medium_wording_is_read_under_the_question_wording() -> None:
    route = HoldingsRoute(
        collection="art",
        museum="clevelandart",
        calls=[call("clevelandart", "artworks.search", query="Twilight in the Wilderness")],
    )
    pick = _pick(
        "clevelandart:1965.233",
        "Twilight in the Wilderness",
        authors=["Frederic Edwin Church (American, 1826–1900)"],
        technique="oil on canvas",
    )
    row = _row(pick, route)
    assert row.fields["medium"].value == "oil on canvas"
    assert row.fields["medium"].path == "facts.technique"
    assert row.fields["medium"].record_id == "clevelandart:1965.233"


def test_corroborated_art_work_keeps_the_museum_attribution_and_medium() -> None:
    route = interpret(
        "In the Chicago collection there is a 1904 painting of a copper kettle on a windowsill "
        "with a harbour beyond it. What object identifier, date and medium does the museum give?"
    )
    assert isinstance(route, HoldingsRoute) and route.collection == "art"
    assert route.museum == "artic" and route.year == 1904
    page = _work_page(
        "Still Life with Copper Kettle",
        "Still Life with Copper Kettle is a 1904 oil painting by Marta Enquist, showing a "
        "copper kettle on a windowsill with a harbour beyond.",
    )
    publisher = Pick(
        0,
        Record(
            id="artic:901",
            kind="document",
            title="Still Life with Copper Kettle",
            identifiers={"artic_artwork": "901"},
            facts={
                "authors": ["Marta Enquist (Swedish, 1865–1932)"],
                "published_at": "1904-01-01T00:00:00Z",
                "medium": "Oil on canvas",
            },
        ),
    )
    run = Stub([("artic:", []), ("wikipedia:", [page]), ("artic:", [publisher])])
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert len(rows) == 1
    row = rows[0]
    assert row.key == "artic:901"
    assert row.fields["identifiers"].value == {"artic_artwork": "901"}
    assert row.fields["authors"].value == ["Marta Enquist (Swedish, 1865–1932)"]
    assert row.fields["medium"].value == "Oil on canvas"
    assert row.fields["medium"].path == "facts.medium"
    assert row.gaps == {}


@pytest.mark.parametrize("credit", ["", " by Nina Browne"])
async def test_reference_without_the_catalog_credit_cannot_corroborate_it(credit):
    route = interpret(
        "A novel about a lighthouse keeper and a hermit who trade letters is on my shelf. "
        "What work identifier does it carry?"
    )
    page = _work_page(
        "The Salt Almanac",
        f"The Salt Almanac is a novel{credit} about a lighthouse keeper and a hermit "
        "who trade letters.",
    )
    catalog = _pick("openlibrary:OL42W", "The Salt Almanac", authors=["Ilse Marchetti"])
    run = Stub([("openlibrary:", []), ("wikipedia:", [page]), ("openlibrary:", [catalog])])
    rows = await collect(run, route)
    if credit:
        assert rows == []
    else:
        assert "creator_confirmation" in rows[0].gaps
        assert all(field.confidence == "candidate" for field in rows[0].fields.values())
        assert any(incomplete for _, incomplete in run.notes)
    assert not any("agree on" in message for message, _ in run.notes)


async def test_one_book_by_the_author_still_needs_the_described_subject():
    route = interpret(
        "Marchetti's novel about a shrinking island is being catalogued. What work identifier "
        "does the record carry?"
    )
    page = _work_page("The Salt Almanac", "The Salt Almanac is a 1978 novel by Ilse Marchetti.")
    catalog = _pick("openlibrary:OL42W", "The Salt Almanac", authors=["Ilse Marchetti"])
    run = Stub([("openlibrary:", []), ("wikipedia:", [page]), ("openlibrary:", [catalog])])
    assert await collect(run, route) == []


@pytest.mark.parametrize(
    ("catalog_name", "catalog_title", "tag", "matched"),
    [
        ("Lucia Basso (Italian, 1898–1980)", "The Crossing", "harbor life", True),
        ("Rita Basso", "The Crossing", "harbor life", False),
        ("Lucia Basso", "Different Crossing", "harbor life", False),
        ("Lucia Basso", "The Crossing", "lantern", False),
    ],
)
def test_museum_and_reference_can_contribute_distinct_clues_only_for_the_same_work(
    catalog_name, catalog_title, tag, matched
):
    route = HoldingsRoute(
        collection="art",
        creator="Lucia Basso",
        creator_strict=False,
        terms=("lantern", "harbor"),
        calls=[call("artic", "artworks.search", query="Lucia Basso lantern harbor")],
    )
    museum = _pick("artic:8741", catalog_title, authors=[catalog_name], labels=[tag])
    page = _work_page(
        "The Crossing",
        "The Crossing is a 1931 painting by the Italian artist Lucia Basso depicting a lantern.",
    )
    run = Stub([("artic:", [museum]), ("wikipedia:", [page])])
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert [row.key for row in rows] == ([museum.record.id] if matched else [])
    if matched:
        assert rows[0].fields["reference_summary"].record_id == page.record.id
        assert len(run.queries) == 2
