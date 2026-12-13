"""Museum and book descriptions: inflected words, places and quotes inside a topic."""

from __future__ import annotations

from pergamon.intents.holdings import (
    HoldingsRoute,
    _content_hits,
    _settle,
    interpret,
)
from pergamon.research import Record
from pergamon.run import Pick


def _pick(identifier: str, title: str, **facts: object) -> Pick:
    return Pick(0, Record(id=identifier, kind="document", title=title, facts=facts))


def _route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute)
    return route


def test_an_inflected_description_word_matches_the_museum_title() -> None:
    route = _route(
        "Which Hendrick Avercamp painting of skating on a frozen river does the "
        "Art Institute of Chicago own?"
    )
    skaters = _pick(
        "artic:1",
        "Skaters on a Frozen River",
        authors=["Hendrick Avercamp\nDutch, 1585-1634"],
        artwork_type="Painting",
    )
    other = _pick(
        "artic:2",
        "Winter Village",
        authors=["Hendrick Avercamp\nDutch, 1585-1634"],
        artwork_type="Painting",
    )
    selected = _settle([other, skaters], route)
    assert selected is not None and selected.record.id == "artic:1"


def test_a_partial_inflection_match_alone_does_not_select_a_work() -> None:
    route = _route(
        "Which Hendrick Avercamp painting of skating on a frozen river does the "
        "Art Institute of Chicago own?"
    )
    lone = _pick(
        "artic:3",
        "Skaters near a Castle",
        authors=["Hendrick Avercamp\nDutch, 1585-1634"],
        artwork_type="Painting",
    )
    assert _settle([lone], route) is None


def test_the_museum_place_and_object_class_count_as_description_evidence() -> None:
    scribe = _pick(
        "artic:4",
        "Statuette of a Scribe",
        authors=["Egyptian; Abydos, Egypt"],
        place_of_origin="Egypt",
        artwork_type="Funerary Object",
    )
    unrelated = _pick(
        "artic:5",
        "Bowl",
        authors=["Maria Santos\nMexican, born 1950"],
        place_of_origin="Mexico",
        artwork_type="Ceramics",
    )
    terms = ("abydos", "egypt", "funerary", "statuette")
    assert _content_hits(terms, scribe) == 4
    assert _content_hits(terms, unrelated) == 0


def test_a_quote_inside_the_topic_is_not_taken_as_the_work_title() -> None:
    route = _route(
        'Which Michel Foucault book examines how modern institutions defined "madness", '
        "and when was it first published?"
    )
    assert route.collection == "book" and route.title is None
    assert route.creator == "Michel Foucault"
    assert "madness" in str(route.calls[0].options["query"])


def test_a_quoted_title_is_still_left_to_the_title_parser() -> None:
    assert interpret('Which year was the novel "The Garden Party Murders" first published?') is None
