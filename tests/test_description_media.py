"""Excluded namesakes, act-before-name wording and described shows in a named TV catalog.

The wording is ordinary and the subjects are invented for the test; what is
checked is the rule, never a remembered answer.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents.entertainment import (
    EntertainmentRoute,
    collect,
    interpret,
    research_route,
    wants_suggestion,
)
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


class StubRun:
    def __init__(self, pages: dict[tuple[str, str], list[Record]], *, question: str) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=10, question=question)
        self.report = SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return self._page(item)[:size]


def _route(question: str, suggestion: str | None = None) -> EntertainmentRoute:
    route = interpret(question, suggestion=suggestion)
    assert isinstance(route, EntertainmentRoute), question
    return route


# --------------------------------------------------------------------------- music

NAMESAKE = (
    "What is the MusicBrainz artist ID of the Welsh folk trio Calico, "
    "as opposed to the Australian pop group of the same name?"
)


def test_act_after_its_kind_is_the_subject_and_the_excluded_group_is_not_searched() -> None:
    route = _route(NAMESAKE)
    assert not wants_suggestion(NAMESAKE)
    assert route.target == "Calico"
    assert route.calls[0].options["query"] == "Calico"


@pytest.mark.parametrize(
    "suggestion",
    [
        "Calico, as opposed to the Australian pop group of the same name",
        "Calico (not the Australian pop group)",
        "Calico, rather than the Australian pop group",
    ],
)
def test_a_proposal_carrying_an_exclusion_names_only_the_act(suggestion: str) -> None:
    question = (
        "Give the MusicBrainz artist ID of the one that is known as a Welsh folk "
        "trio, as opposed to the Australian pop group of the same name."
    )
    route = _route(question, suggestion)
    assert route.target == "Calico"
    assert route.calls[0].options["query"] == "Calico"


async def test_a_namesake_described_in_the_exclusion_does_not_win_on_its_wording() -> None:
    run = StubRun(
        {
            ("musicbrainz", "artists.search"): [
                Record(
                    id="artist:pop",
                    kind="entity",
                    title="Calico",
                    facts={"summary": "Australian pop group", "labels": ["pop", "australian"]},
                ),
                Record(
                    id="artist:folk",
                    kind="entity",
                    title="Calico",
                    facts={"summary": "Welsh folk trio", "labels": ["folk", "welsh"]},
                ),
            ]
        },
        question=NAMESAKE,
    )
    rows = await collect(run, _route(NAMESAKE))
    assert [row.key for row in rows] == ["artist:folk"]


async def test_namesakes_stay_visible_when_nothing_separates_them() -> None:
    run = StubRun(
        {
            ("musicbrainz", "artists.search"): [
                Record(id="artist:1", kind="entity", title="Calico", facts={}),
                Record(id="artist:2", kind="entity", title="Calico", facts={}),
            ]
        },
        question=NAMESAKE,
    )
    rows = await collect(run, _route(NAMESAKE))
    assert {row.key for row in rows} == {"artist:1", "artist:2"}


def test_a_name_after_a_kind_word_needs_a_capital() -> None:
    question = "What is the MusicBrainz artist ID of the band formed in Leeds in 1990?"
    assert _route(question).target is None


# --------------------------------------------------------------------------- series

CATALOG_DESCRIPTION = (
    "On TVmaze, which drama is about a retired lighthouse keeper's family who "
    "inherit a failing ferry company, and what is its TVmaze ID?"
)


def test_a_described_show_in_a_named_catalog_asks_for_a_title_not_nothing() -> None:
    assert wants_suggestion(CATALOG_DESCRIPTION)
    assert _route(CATALOG_DESCRIPTION).clarify


def test_a_described_show_in_a_named_catalog_is_nominated_by_its_description() -> None:
    route = research_route(CATALOG_DESCRIPTION)
    assert isinstance(route, EntertainmentRoute)
    assert route.medium == "television" and not route.clarify
    assert route.calls[0].provider == "wikipedia"
    query = str(route.calls[0].options["query"])
    assert "lighthouse" in query and "tvmaze" not in query.casefold()


def test_a_named_catalog_with_a_title_still_looks_the_title_up() -> None:
    route = _route("What does TVmaze list as the status of the sitcom Frasier?")
    assert route.target == "Frasier"


def test_a_place_in_the_description_is_not_taken_for_the_title() -> None:
    route = _route(
        "What genre does TVmaze assign to the crime drama shot in Baltimore harbour, Ozark?"
    )
    assert route.target == "Ozark"


def test_two_titles_not_marked_as_places_stay_ambiguous() -> None:
    route = interpret("What does TVmaze list for Cheers or Frasier?")
    assert route is None or route.target is None
