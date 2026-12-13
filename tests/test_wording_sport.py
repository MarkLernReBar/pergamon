"""Sport and act identification from further natural wordings.

Each case uses a made-up club, act or round so that the shared language pattern
is what is under test: a verb the frame did not list, a round label that looks
like a name, a destination run that swallowed the next word. Subjects are never
taken from an evaluation answer, and near misses stay unclaimed.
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


# ------------------------------------------------------------------ team feed


@pytest.mark.parametrize(
    "verb", ("belong to", "belonged to", "sit in", "finish in", "appear under")
)
def test_a_division_question_with_another_verb_still_names_the_club(verb: str) -> None:
    route = _route(
        f"Which division did the Harbor Gulls {verb} for 2019, and what numeric "
        "team id does the league's team feed list for them?"
    )
    assert route.medium == "team"
    assert route.target == "Harbor Gulls"
    assert route.calls[0].options == {"query": "Harbor Gulls", "season": 2019}


def test_a_division_question_without_a_feed_cue_stays_unclaimed() -> None:
    assert interpret("Which division did the Harbor Gulls belong to in 2019?") is None


async def test_a_belong_question_selects_only_the_record_of_that_season() -> None:
    question = (
        "Which division did the Harbor Gulls belong to for 2019, and what numeric "
        "team id does the league's team feed list for them?"
    )
    route = _route(question)
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record("entity", "mlb-stats:team/7", "Harbor Gulls", season=2018, division="East"),
                record("entity", "mlb-stats:team/8", "Harbor Gulls", season=2019, division="West"),
            ],
            ("nhl", "teams.search"): [],
        },
        question=question,
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["mlb-stats:team/8"]


# ------------------------------------------------------------------- relocation


def test_a_relocation_destination_stops_before_the_next_clause() -> None:
    route = _route(
        "A defunct NHL franchise moved from Harbor Falls to Port Stanley and lasted just "
        "the 1951-52 season. What name does the team feed use for it, and what id is it under?"
    )
    assert route.medium == "nhl"
    assert route.origin == "Harbor Falls"
    assert route.city == "Port Stanley"
    assert [item.options for item in route.calls] == [
        {"query": "Port Stanley"},
        {"query": "Harbor Falls"},
    ]


async def test_a_relocated_club_is_chosen_by_franchise_not_by_city_alone() -> None:
    question = (
        "A defunct NHL franchise moved from Harbor Falls to Port Stanley and lasted just "
        "the 1951-52 season. What name does the team feed use for it, and what id is it under?"
    )
    route = _route(question)
    run = StubRun(
        {
            ("nhl", "teams.search"): [
                record("entity", "nhl:team/90", "Port Stanley Marlins", franchise_id=12),
                record("entity", "nhl:team/91", "Port Stanley Rovers", franchise_id=55),
            ]
        },
        question=question,
    )
    # Both calls read the same page: the origin page holds the franchise-12 club too.
    run.pages[("nhl", "teams.search")].append(
        record("entity", "nhl:team/12", "Harbor Falls Hawks", franchise_id=12)
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["nhl:team/90"]


# -------------------------------------------------------------------- fixtures


def test_a_round_label_is_not_read_as_a_club() -> None:
    route = _route(
        "Matchday 9 of the 2019-20 Bundesliga began on a Saturday, with one match "
        "kicking off at 15:30 UTC. Which two teams played?"
    )
    assert route.medium == "bundesliga"
    assert route.target is None
    assert route.matchday == 9 and route.season == 2019
    assert route.weekday == 5 and route.kickoff == "15:30"


def test_a_club_named_after_the_round_label_is_still_the_club() -> None:
    route = _route(
        "Matchday 12 of the 2018-19 Bundesliga was played on 14 December 2018 and included "
        "a home game for Eintracht Teststadt. Who did they play?"
    )
    assert route.target == "Eintracht Teststadt"
    assert route.side == "home" and route.date == "2018-12-14"


async def test_a_fixture_found_by_weekday_and_kickoff_alone_is_selected() -> None:
    question = (
        "Matchday 9 of the 2019-20 Bundesliga began on a Saturday, with one match "
        "kicking off at 15:30 UTC. Which two teams played?"
    )
    route = _route(question)
    run = StubRun(
        {
            ("openliga", "matches.matchday"): [
                record(
                    "event", "openliga:1", "Alpha vs Beta",
                    home_team="Alpha", away_team="Beta",
                    kickoff_utc="2019-10-26T15:30:00Z", matchday=9,
                ),
                record(
                    "event", "openliga:2", "Gamma vs Delta",
                    home_team="Gamma", away_team="Delta",
                    kickoff_utc="2019-10-26T18:30:00Z", matchday=9,
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["openliga:1"]


async def test_two_fixtures_that_fit_the_same_clues_stay_candidates() -> None:
    question = (
        "Matchday 9 of the 2019-20 Bundesliga began on a Saturday, with one match "
        "kicking off at 15:30 UTC. Which two teams played?"
    )
    route = _route(question)
    same = {"kickoff_utc": "2019-10-26T15:30:00Z", "matchday": 9}
    run = StubRun(
        {
            ("openliga", "matches.matchday"): [
                record(
                    "event",
                    "openliga:1",
                    "Alpha vs Beta",
                    home_team="Alpha",
                    away_team="Beta",
                    **same,
                ),
                record(
                    "event",
                    "openliga:2",
                    "Gamma vs Delta",
                    home_team="Gamma",
                    away_team="Delta",
                    **same,
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, route)
    assert len(rows) == 2
    assert any(incomplete for _, incomplete in run.notes)


# ------------------------------------------------------------------------ acts


def test_an_act_described_by_what_it_wore_and_its_split_is_music() -> None:
    question = (
        "Which artist entry is the Danish folk trio who wore matching capes on stage and "
        "announced they were splitting up in 2016, and what tags describe their style?"
    )
    route = _route(question)
    assert route.medium == "music"
    assert route.calls[0].provider == "wikipedia"
    query = str(route.calls[0].options["query"])
    assert "danish" in query and "folk" in query and "capes" in query


@pytest.mark.parametrize(
    "question",
    (
        "How many albums did the band who wore capes and announced they were splitting up release?",
        "Which duo of auditors wore name badges at the 2016 audit, "
        "and what tags describe its work?",
    ),
)
def test_a_count_or_unrelated_duo_is_not_claimed_as_an_act(question: str) -> None:
    route = research_route(question)
    assert not (isinstance(route, EntertainmentRoute) and route.medium == "music")
