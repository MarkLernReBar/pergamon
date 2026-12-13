"""Framing verbs, authoring subjects and whole-description ranking, on synthetic subjects."""

from __future__ import annotations

import asyncio

import pytest

from pergamon.intent import interpret
from pergamon.intents.holdings import HoldingsRoute, _described_title
from pergamon.papers import PaperRoute
from pergamon.research import Record
from pergamon.run import Pick


def _holdings(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _paper(question: str) -> PaperRoute:
    route = interpret(question)
    assert isinstance(route, PaperRoute), question
    return route


@pytest.mark.parametrize(
    "question",
    [
        "Odalys Q. Vantongeren wrote a novel about a lighthouse keeper on a drifting island. "
        "Which work identifier does the catalogue carry for it?",
        "Odalys Q. Vantongeren authored a novel about a lighthouse keeper on a drifting island. "
        "Which work identifier does the catalogue carry for it?",
    ],
)
def test_the_subject_of_an_authoring_verb_is_the_required_creator(question: str) -> None:
    route = _holdings(question)
    assert route.creator == "Odalys Q Vantongeren"
    assert route.creator_strict is True
    assert not {"wrote", "authored"} & set(route.terms)
    assert "wrote" not in str(route.calls[0].options["query"])


def test_a_person_before_a_verb_that_is_not_authoring_is_not_a_creator() -> None:
    route = _holdings(
        "Odalys Vantongeren admired a novel about a lighthouse keeper on a drifting island. "
        "Which work identifier does the catalogue carry for it?"
    )
    assert route.creator_strict is False


def test_a_collection_that_includes_a_work_does_not_search_for_the_verb() -> None:
    route = _holdings(
        "Cleveland's collection includes a Baroque canvas of Saint Quillan being tied to his "
        "cross. I need its accession number and the medium recorded."
    )
    assert "includes" not in route.terms
    assert "includes" not in str(route.calls[0].options["query"]).split()
    # The describing words that follow the framing verb are kept.
    assert {"quillan", "cross"} <= set(route.terms)


def _page(title: str, intro: str) -> Pick:
    first = intro.split("\n", 1)[0]
    record = Record(
        id=f"reference:{title}",
        kind="document",
        title=title,
        facts={"summary": first, "extract": intro},
    )
    return Pick(0, record)


class Search:
    def __init__(self, pages: list[Pick]) -> None:
        self.pages = pages
        self.remaining = 6
        self.notes: list[tuple[str, bool]] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [[]]

    async def read(self, item: object, size: int = 10, **kwargs: object) -> list[Pick]:
        return self.pages

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def test_a_page_matching_the_whole_description_beats_one_matching_the_search_words() -> None:
    route = _holdings(
        "Odalys Q. Vantongeren wrote a novel about a cartographer sailing a country where "
        "citizens have no fixed surnames. Which work identifier does the catalogue carry for it?"
    )
    # The search carries only the longest clues; the rest still describe the work.
    assert {"country", "fixed"}.isdisjoint(route.terms) and {"country", "fixed"} <= set(route.clues)
    sought = _page(
        "The Salt Atlas",
        "The Salt Atlas is a novel by Odalys Q. Vantongeren about a cartographer sailing "
        "among citizens.\nIn the country it describes, no one holds a fixed family name.",
    )
    decoy = _page(
        "Surnames of the Citizens",
        "Surnames of the Citizens is a novel by Odalys Q. Vantongeren. A cartographer "
        "sailing on a ship records the surnames of citizens.",
    )
    found = asyncio.run(_described_title(Search([decoy, sought]), route))  # type: ignore[arg-type]
    assert found is not None and found[0] == "The Salt Atlas"


@pytest.mark.parametrize(
    "question",
    [
        "For a citation of the 1931 Quennell article that launched wave kinetics, the one dealing "
        "with the thermodynamics of floating bodies, what is its title, journal and DOI?",
        "For a citation of the 1931 Quennell paper on the thermodynamics of floating bodies, "
        "what is its title, journal and DOI?",
    ],
)
def test_a_surname_before_the_work_noun_credits_the_work(question: str) -> None:
    route = _paper(question)
    assert route.authors == ["Quennell"]
    query = str(route.calls[0].options["query"]).split()
    assert query[0] == "Quennell"
    assert not {"launched", "dealing", "one", "ran"} & set(query)


@pytest.mark.parametrize(
    "question",
    [
        "Paper citations matter. Give me the DOI for the 1931 report on floating bodies.",
        "I need the journal and DOI for the 1931 article on the thermodynamics of floating bodies.",
    ],
)
def test_a_sentence_opener_or_lowercase_noun_phrase_is_not_a_surname(question: str) -> None:
    route = interpret(question)
    assert not isinstance(route, PaperRoute) or not route.authors
