"""Title extraction for literary forms and museum possessives, and shared-title handling.

Every case invents its works, so the assertions test how a work is identified rather
than recall of any real object or book.
"""

from __future__ import annotations

import asyncio

from pergamon.intents.holdings import (
    HoldingsRoute,
    _select,
    collect,
    explicit_title,
    interpret,
)
from pergamon.research import Record
from pergamon.run import Pick


def _route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _pick(identifier: str, title: str, **facts: object) -> Pick:
    return Pick(0, Record(id=identifier, kind="document", title=title, facts=facts))


class _Stub:
    remaining = 5

    def __init__(self, picks: list[Pick]) -> None:
        self._picks = picks
        self.notes: list[tuple[str, bool]] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [self._picks]

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def test_a_literary_form_before_a_title_names_the_work() -> None:
    assert explicit_title(
        "In Open Library, what is the work ID of Ada Venn's essay The Lantern Years?"
    ) == "The Lantern Years"
    assert explicit_title("When was Noor Haig's poem A Garden of Salt first published?") == (
        "A Garden of Salt"
    )
    assert explicit_title("Who wrote the play Winter At The Weir, and when?") == (
        "Winter At The Weir"
    )
    # A description after the noun is still not a title.
    assert explicit_title("Which essay about ferries was written in 1950?") is None


def test_an_essay_title_with_an_article_and_possessive_routes_to_a_titled_book_search() -> None:
    route = _route(
        "In Open Library, what is the work ID and first publication year of Ada Venn's "
        "essay A House of One's Making?"
    )
    assert route.title == "A House of One's Making"
    assert route.creator == "Ada Venn" and route.creator_strict
    assert route.calls[0].options["query"] == (
        'title:"A House of One\'s Making" author:"Ada Venn"'
    )


def test_a_title_match_beats_a_more_catalogued_neighbour() -> None:
    route = _route(
        "In Open Library, what year was Ada Venn's essay The Lantern Years first published?"
    )
    exact = _pick(
        "ol:1", "The Lantern Years", authors=["Ada Venn"], first_publish_year=1931, edition_count=4
    )
    neighbour = _pick(
        "ol:2",
        "The Lantern Years and Other Essays",
        authors=["Ada Venn"],
        first_publish_year=1990,
        edition_count=400,
    )
    assert _select([neighbour, exact], route, route.terms) == exact


def test_a_museum_possessive_before_a_title_is_a_candidate_title() -> None:
    route = _route(
        "What is the accession number and material of the Cleveland Museum of Art's "
        "Harbor Lantern at Dusk, and what kind of object is it?"
    )
    assert route.title is None
    assert route.candidate_title == "Harbor Lantern at Dusk"
    assert route.calls[0].options["query"] == "Harbor Lantern at Dusk"
    assert route.described_calls
    chicago = _route("What is the medium of the Art Institute of Chicago's Salt Pans Study?")
    assert chicago.candidate_title == "Salt Pans Study"


def test_a_museum_possessive_before_a_description_is_not_a_title() -> None:
    for question in (
        "Which of the Cleveland Museum of Art's collection records mention a lantern?",
        "Which of the Art Institute of Chicago's Mary Quinn paintings shows a harbor?",
    ):
        route = interpret(question)
        assert route is None or route.candidate_title is None, question


def test_one_title_on_a_painting_and_a_sculpture_is_listed_not_chosen() -> None:
    route = _route(
        "What is the accession number and material of the Cleveland Museum of Art's "
        "Harbor Lantern at Dusk, and what kind of object is it?"
    )
    statue = _pick("c:1", "Harbor Lantern at Dusk", object_type="Sculpture", technique="Bronze")
    # The painting carries a date; a fuller record must not decide which object was meant.
    painting = _pick(
        "c:2",
        "Harbor Lantern at Dusk",
        object_type="Painting",
        technique="oil on canvas",
        date_display="c. 1780",
    )
    part = _pick("c:3", "Handle for Harbor Lantern at Dusk", object_type="Sculpture")
    run = _Stub([part, painting, statue])
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert {row.key for row in rows} == {"c:1", "c:2"}
    for row in rows:
        assert "ambiguous" in row.gaps
        assert all(cell.confidence == "candidate" for cell in row.fields.values())
    assert any(incomplete for _, incomplete in run.notes)


def test_a_named_kind_of_object_still_selects_among_shared_titles() -> None:
    route = _route(
        "What is the accession number of the Cleveland Museum of Art's painting titled "
        "Harbor Lantern at Dusk?"
    )
    statue = _pick("c:1", "Harbor Lantern at Dusk", object_type="Sculpture")
    painting = _pick("c:2", "Harbor Lantern at Dusk", object_type="Painting")
    rows = asyncio.run(collect(_Stub([statue, painting]), route))  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["c:2"]
    assert not rows[0].gaps


def test_duplicate_records_of_one_kind_still_prefer_the_credited_one() -> None:
    route = _route(
        "What is the accession number of the Art Institute of Chicago's painting titled "
        "Marsh Hours?"
    )
    bare = _pick("a:1", "Marsh Hours", artwork_type="Painting")
    credited = _pick(
        "a:2", "Marsh Hours", artwork_type="Painting", authors=["Lee Park"], date_display="1901"
    )
    assert _select([bare, credited], route, route.terms) == credited
