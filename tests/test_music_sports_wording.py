"""Identification from alternate wording: retired acts, release verbs, seasonal clubs.

Every subject here is generic and none is taken from an evaluation answer. The
cases check that the description's own clues choose the catalogue, and that a
near miss still stays unclaimed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents.entertainment import (
    EntertainmentRoute,
    collect,
    interpret,
    research_route,
)
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def record(kind: str, identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind=kind, title=title, facts=facts)


class StubRun:
    def __init__(self, pages: dict[tuple[str, str], list[Record]], *, question: str = "") -> None:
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

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [self._page(item)[:size] for item in items]


def _route(question: str) -> EntertainmentRoute:
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


def test_a_retired_act_named_only_by_description_is_music() -> None:
    question = (
        "A Canadian synth trio that wore mirrored visors called it a day in 2019. "
        "Which artist entry represents them, and which tags describe its style?"
    )
    route = _route(question)
    assert route.medium == "music"
    assert route.calls[0].provider == "wikipedia"
    query = str(route.calls[0].options["query"])
    assert "canadian" in query and "synth" in query
    for noise in ("which", "tags", "style", "represents"):
        assert noise not in query.split()


def test_a_release_named_with_put_out_keeps_the_title_and_year() -> None:
    question = (
        "Which Irish rock band, formed in Dublin in 1976, put out Wide Horizon in 1983? "
        "Give the band's name and the style tags on its artist entry."
    )
    route = _route(question)
    assert route.release == ("Wide Horizon", "1983")
    assert route.calls[0].provider == "wikipedia"
    query = str(route.calls[0].options["query"])
    assert "Wide Horizon" in query and "1983" in query
    assert "put" not in query.split() and "out" not in query.split()


@pytest.mark.parametrize(
    "question",
    (
        "Which duo won the chemistry prize in 2019, and what tags describe its work?",
        "Which publisher put out the almanac in 1998, and what tags describe its style?",
    ),
)
def test_near_misses_are_not_claimed_as_music(question: str) -> None:
    assert interpret(question) is None
    assert research_route(question) is None


def test_a_seasonal_club_without_a_named_league_uses_both_directories() -> None:
    route = _route(
        "In the 2021 season, which division were the Riverside Comets in, and what "
        "numeric team id does the league's team feed give them?"
    )
    assert route.medium == "team"
    assert [item.provider for item in route.calls] == ["mlb-stats", "nhl"]
    assert route.calls[0].options == {"query": "Riverside Comets", "season": 2021}
    assert route.calls[1].options == {"query": "Riverside Comets"}
    assert route.season == 2021 and route.target == "Riverside Comets"


def test_a_division_alone_does_not_select_a_league() -> None:
    assert interpret("In the 2021 season, which division were the Riverside Comets in?") is None


def test_a_plural_possessive_club_name_is_queried_without_the_apostrophe() -> None:
    route = _route("In the NHL team feed, what number is recorded as the Lakeside Otters' team id?")
    assert route.medium == "nhl"
    assert route.calls[0].options == {"query": "Lakeside Otters"}
    assert route.target == "Lakeside Otters"


async def test_a_club_record_from_another_season_is_not_selected() -> None:
    question = (
        "In the 2021 season, which division were the Riverside Comets in, and what "
        "numeric team id does the league's team feed give them?"
    )
    route = _route(question)
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record(
                    "entity",
                    "mlb-stats:team/90",
                    "Riverside Comets",
                    season=2020,
                    division="West",
                    venue="Comet Park",
                )
            ],
            ("nhl", "teams.search"): [],
        },
        question=question,
    )
    assert await collect(run, route) == []


async def test_a_matching_season_selects_the_club_and_states_the_limit() -> None:
    question = (
        "In the 2021 season, which division were the Riverside Comets in, and what "
        "numeric team id does the league's team feed give them?"
    )
    route = _route(question)
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record(
                    "entity",
                    "mlb-stats:team/91",
                    "Riverside Comets",
                    season=2021,
                    division="West",
                    venue="Comet Park",
                )
            ],
            ("nhl", "teams.search"): [],
        },
        question=question,
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["mlb-stats:team/91"]
    assert any("season" in message for message, _ in run.notes)
