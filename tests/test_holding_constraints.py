"""Selection constraints for described holdings: contrasts and author-first forms."""

from __future__ import annotations

import asyncio

from pergamon.intents import call
from pergamon.intents.holdings import (
    HoldingsRoute,
    _creator_facts,
    _eligible,
    _select,
    collect,
    interpret,
)
from pergamon.research import Record
from pergamon.run import Pick


def _route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


def test_a_contrast_refuses_the_variant_and_keeps_it_out_of_the_search() -> None:
    route = _route(
        "Adele Kern's 1907 portrait of a woman in gold, not the earlier charcoal study, "
        "is held by an Ohio art museum. What accession number and medium do the museum's "
        "records give?"
    )
    assert {"earlier", "charcoal", "study"}.issubset(route.exclude)
    assert not {"earlier", "charcoal", "study"}.intersection(route.terms)

    final = Pick(
        0,
        _record(
            "clevelandart:1907.1",
            "Woman in Gold",
            authors=["Adele Kern"],
            published_at="1907-01-01T00:00:00Z",
            labels=["portraits", "gold"],
        ),
    )
    study = Pick(
        0,
        _record(
            "clevelandart:1907.2",
            "Study for Woman in Gold",
            authors=["Adele Kern"],
            published_at="1907-01-01T00:00:00Z",
            labels=["portraits", "gold"],
        ),
    )
    assert _select([study, final], route, route.terms) is final
    # Only the ruled-out variant is returned: that is uncertainty, not a match.
    assert _select([study], route, route.terms) is None


def test_a_contrast_binds_without_a_named_artist_title_or_year() -> None:
    route = _route(
        "The completed harbour at dusk picture, not the oil sketch, is in the Cleveland "
        "museum's collection records. What accession number does it have?"
    )
    assert route.year is None and route.title is None and route.creator is None
    assert {"oil", "sketch"}.issubset(route.exclude)

    final = Pick(0, _record("clevelandart:2001.1", "Harbour at Dusk"))
    sketch = Pick(0, _record("clevelandart:2001.2", "Oil Sketch for Harbour at Dusk"))
    assert _select([sketch, final], route, route.terms) is final
    assert _select([final, sketch], route, route.terms) is final


def test_a_contrast_still_binds_when_the_title_is_supplied() -> None:
    route = HoldingsRoute(
        collection="art",
        title="Harbour at Dusk",
        creator="Adele Kern",
        year=1907,
        exclude=("oil", "sketch"),
        calls=[call("artic", "artworks.search", query="Adele Kern Harbour at Dusk")],
    )
    final = Pick(
        0,
        _record(
            "artic:1",
            "Harbour at Dusk",
            authors=["Adele Kern"],
            published_at="1907-01-01T00:00:00Z",
        ),
    )
    sketch = Pick(
        0,
        _record(
            "artic:2",
            'Oil Sketch for "Harbour at Dusk"',
            authors=["Adele Kern"],
            published_at="1907-01-01T00:00:00Z",
        ),
    )
    assert _select([sketch, final], route, ()) is final
    assert _select([final, sketch], route, ()) is final


def test_an_author_first_book_form_attributes_the_maker_without_by() -> None:
    route = _route(
        "That 1962 Adele Kern book on salt marshes is in the open book catalog. What is "
        "the main work identifier, and who is the author as catalogued?"
    )
    assert route.collection == "book"
    assert route.creator == "Adele Kern" and route.creator_strict
    assert route.year == 1962
    # The name is the author field, not subject evidence for the book.
    assert not {"adele", "kern"}.intersection(route.terms)
    query = str(route.calls[0].options["query"])
    assert 'author:"Adele Kern"' in query and "first_publish_year:1962" in query


def test_an_author_first_form_prefers_the_authors_book_over_a_work_about_it() -> None:
    route = _route(
        "That 1962 Adele Kern book on salt marshes is in the open book catalog. What is "
        "the main work identifier, and who is the author as catalogued?"
    )
    book = Pick(
        0,
        _record(
            "openlibrary:W1",
            "The Salt Marsh Year",
            authors=["Adele Kern"],
            first_publish_year=1962,
            labels=["Salt marshes"],
        ),
    )
    about = Pick(
        0,
        _record(
            "openlibrary:W2",
            "Notes on Adele Kern's Salt-Marsh Essays",
            authors=["Orrin Vale"],
            first_publish_year=1962,
            labels=["Salt marshes"],
        ),
    )
    assert _select([about, book], route, route.terms) is book
    assert _select([about], route, route.terms) is None
    # A title naming the author is about the author even when the author field agrees.
    credited_about = Pick(
        0,
        _record(
            "openlibrary:W3",
            "Notes on Adele Kern's Salt-Marsh Essays",
            authors=["Adele Kern"],
            first_publish_year=1962,
            labels=["Salt marshes"],
        ),
    )
    assert not _eligible(credited_about, route, route.terms)


def test_a_year_before_a_title_phrase_does_not_make_title_words_a_creator() -> None:
    creator, strict = _creator_facts(
        "The 1860 Tide Tables book is in the open catalog.",  # no topic after "book"
        title=None,
        author_first=True,
    )
    assert creator is None and not strict
    assert interpret("The 1860 Tide Tables book is in the open catalog.") is None


def test_an_implied_museum_still_binds_and_its_instruction_words_are_not_clues() -> None:
    route = _route(
        "Halden Marsh's 1893 river crossing is in an Ohio art museum's open-access "
        "catalog. It gives what accession number and stated medium?"
    )
    assert route.collection == "art"
    assert route.museum == "clevelandart"
    assert [item.provider for item in route.calls] == ["clevelandart"]
    assert "river" in route.terms
    assert not {"accession", "stated", "catalog"}.intersection(route.terms)


def test_a_possession_clause_describes_a_film_but_an_item_identifier_stays_exact() -> None:
    route = _route(
        "A lighthouse keeper and his boat in a 1920 silent short, preserved in a public "
        "digital film archive. Find it and give the archive item identifier."
    )
    assert route.collection == "film" and route.year == 1920
    assert "lighthouse" in route.terms and "identifier" not in route.terms
    # A supplied identifier is a record request, not a phrase to be described.
    assert interpret(
        "The archive item with identifier LSC112018, not the restored copy, is a "
        "civil-defense film."
    ) is None


def test_a_list_request_is_not_answered_with_one_record() -> None:
    assert interpret(
        "List the paintings of Adele Kern in the Chicago museum's collection records."
    ) is None
    assert interpret("List the books by Adele Kern in the open library catalog.") is None


def test_collect_reports_uncertainty_when_only_the_excluded_variant_is_returned() -> None:
    route = _route(
        "Adele Kern's 1907 portrait of a woman in gold, not the earlier charcoal study, "
        "is held by an Ohio art museum. What accession number and medium do the museum's "
        "records give?"
    )
    study = Pick(
        0,
        _record(
            "clevelandart:1907.2",
            "Study for Woman in Gold",
            authors=["Adele Kern"],
            published_at="1907-01-01T00:00:00Z",
            labels=["portraits", "gold"],
        ),
    )

    class Stub:
        remaining = 0

        def __init__(self) -> None:
            self.notes: list[tuple[str, bool]] = []

        async def read(self, item: object, size: int = 10) -> list[Pick]:
            return [study]

        async def read_many(
            self, items: object, size: int, **kwargs: object
        ) -> list[list[Pick]]:
            return [[study]]

        def note(self, message: str, *, incomplete: bool = False) -> None:
            self.notes.append((message, incomplete))

    run = Stub()
    assert asyncio.run(collect(run, route)) == []  # type: ignore[arg-type]
    assert run.notes and run.notes[-1][1]


def test_a_plural_in_the_description_does_not_make_one_catalog_id_a_list() -> None:
    from pergamon.intent import interpret as route_question

    for question, provider in (
        (
            "A book that compares a poet's letters with a painter's prints is in the "
            "catalog. What work identifier does it have?",
            "openlibrary",
        ),
        (
            "A winter harbor with ships and fog is among the familiar works in the "
            "Chicago collection. What object number does the museum give it?",
            "artic",
        ),
    ):
        route = route_question(question)
        assert isinstance(route, HoldingsRoute)
        assert route.calls[0].provider == provider


def test_an_identifier_for_each_work_still_requires_list_support() -> None:
    assert interpret(
        "List the prints of old ships in the Chicago museum. Give the object number for each."
    ) is None
    assert interpret("Which books about ships have a catalog identifier?") is None


def test_author_possessive_is_not_part_of_the_catalog_query() -> None:
    for suffix in ("'s", "’s"):
        route = _route(
            f"Marie O'Neill{suffix} 1981 book about songbirds is in the book catalog. "
            "What work identifier does it have?"
        )
        assert route.creator == "Marie O'Neill" and route.creator_strict
        assert 'author:"Marie O\'Neill"' in str(route.calls[0].options["query"])
