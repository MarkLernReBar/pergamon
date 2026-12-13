"""Holdings answers: where a title ends, who owns a possessive, and catalog-only matches."""

from __future__ import annotations

import asyncio

from pergamon.intents import call
from pergamon.intents.holdings import (
    HoldingsRoute,
    _select,
    _settle,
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
        self.notes: list[str] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [self._picks]

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append(message)


def test_a_title_stops_before_the_date_question_and_before_the_catalogue_named_after_it() -> None:
    assert explicit_title(
        "In what year was Zora Neale Hurston's novel Their Eyes Were Watching God first published?"
    ) == "Their Eyes Were Watching God"
    assert explicit_title(
        "What accession number does Degas's painting The Dance Class have at the Cleveland "
        "Museum of Art?"
    ) == "The Dance Class"
    assert explicit_title(
        "Which painting titled Harbor Fog in the Art Institute of Chicago is oldest?"
    ) == "Harbor Fog"


def test_capitalised_words_inside_a_title_do_not_end_it() -> None:
    assert explicit_title("Find the novel titled Have You Seen Her Did Not Say") == (
        "Have You Seen Her Did Not Say"
    )
    question = "Who painted the canvas titled Do Not Go Gentle at the Cleveland Museum of Art?"
    assert explicit_title(question) == "Do Not Go Gentle"


def test_a_quoted_title_case_phrase_may_open_with_a_description_word() -> None:
    question = "Which Whistler print begins 'Which Way The Wind Blows' in the Art Institute?"
    assert explicit_title(question) == "Which Way The Wind Blows"
    # A quoted sentence is still a description, not a title.
    assert explicit_title("Which print shows 'that which the sailors feared'?") is None


def test_the_museum_that_owns_the_collection_is_not_the_maker() -> None:
    route = _route(
        "Who made the Art Institute of Chicago's etching titled Salt Marsh Study, and when?"
    )
    assert route.title == "Salt Marsh Study" and route.creator is None
    route = _route("Who made the Cleveland Museum of Art's print titled Reef Light - Dusk?")
    assert route.creator is None
    # A lone dash is a search operator; the title words alone are what the museum indexes.
    assert route.calls[0].options["query"] == "Reef Light Dusk"


def test_a_possessive_inside_the_title_is_not_the_author() -> None:
    route = _route("Who wrote the novel Marta's Kingdom, and when did it first come out?")
    assert route.title == "Marta's Kingdom" and route.creator is None
    exact = _pick("book:1", "Marta's Kingdom", authors=["Ruth Vale"], first_publish_year=1971)
    other = _pick("book:2", "Marta Kingdom", authors=["Lee Park"], first_publish_year=2019)
    assert _select([other, exact], route, route.terms) == exact


def test_a_prefix_title_selects_the_record_that_continues_it() -> None:
    route = _route(
        "What is the full title of Mara Quinn's painting at the Art Institute of Chicago "
        "that begins 'Where The River Bends'?"
    )
    assert route.title == "Where The River Bends"
    full = _pick(
        "artic:1", "Where The River Bends Twice (The Ford)", authors=["Mara Quinn (American)"]
    )
    decoy = _pick("artic:2", "Quiet Water", authors=["Mara Quinn (American)"])
    assert _select([decoy, full], route, route.terms) == full


def test_a_description_that_states_the_whole_title_selects_that_object() -> None:
    route = _route(
        "At the Art Institute of Chicago, which marble relief shows Orpheus Charming the "
        "Beasts, and where is it from?"
    )
    assert route.title is None
    exact = _pick(
        "artic:10",
        "Orpheus Charming the Beasts (Roman Copy)",
        labels=["Orpheus", "animals", "myth"],
        authors=["Rome"],
    )
    related = _pick(
        "artic:11",
        "Beasts of the Field with Orpheus",
        labels=["Orpheus", "animals"],
        authors=["Rome"],
    )
    assert _settle([related, exact], route) == exact
    # Two records stating the same words are not told apart by the question.
    twin = _pick(
        "artic:12", "Orpheus Charming the Beasts", labels=["Orpheus", "animals"], authors=["Rome"]
    )
    assert _settle([twin, exact], route) is None
    # A title that only contains the phrase is not the phrase.
    longer = _pick(
        "artic:13",
        "Study for Orpheus Charming the Beasts and Birds",
        labels=["Orpheus", "animals"],
        authors=["Rome"],
    )
    assert _settle([related, longer], route) is None


def test_a_translated_title_found_by_the_title_search_is_kept_with_a_note() -> None:
    question = (
        "What is the original Italian title of Umberto Eco's novel The Name of the Rose, "
        "and when did it appear?"
    )
    route = _route(question)
    assert 'title:"The Name of the Rose"' in str(route.calls[0].options["query"])
    translated = _pick(
        "book:9", "Il nome della rosa", authors=["Umberto Eco"], first_publish_year=1980
    )
    run = _Stub([translated])
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.fields["title"].value == "Il nome della rosa"
    assert any("different catalogued title" in note for note in run.notes)


def test_a_translated_title_is_not_guessed_without_one_credited_work() -> None:
    route = _route(
        "What is the original Italian title of Umberto Eco's novel The Name of the Rose?"
    )
    first = _pick("book:9", "Il nome della rosa", authors=["Umberto Eco"])
    second = _pick("book:8", "Postille a Il nome della rosa", authors=["Umberto Eco"])
    stranger = _pick("book:7", "Il nome della rosa", authors=["Someone Else"])
    assert asyncio.run(collect(_Stub([first, second]), route)) == []  # type: ignore[arg-type]
    assert asyncio.run(collect(_Stub([stranger]), route)) == []  # type: ignore[arg-type]
    untitled = HoldingsRoute(
        collection="book",
        creator="Umberto Eco",
        calls=[call("openlibrary", "books.search", query='author:"Umberto Eco"')],
    )
    assert asyncio.run(collect(_Stub([first]), untitled)) == []  # type: ignore[arg-type]
