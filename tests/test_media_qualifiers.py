"""Subjects read out of qualifier-heavy sentences.

A description can name a work without a title, and a fixture question can name a
club in the possessive without naming its league. The cases below use invented
works and clubs, so what is checked is the rule (a described setting, a place
name that identifies a club, a completed season's final round) rather than a
remembered answer. No case reaches the network.
"""

from __future__ import annotations

from types import SimpleNamespace

from pergamon.intent import interpret as dispatch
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
    """One page per call; options such as a league choose which page that is."""

    def __init__(self, pages: dict[tuple[str, ...], list[Record]], *, question: str = "") -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=10, question=question)
        self.report = SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []
        self.calls: list[RecordCall] = []
        self.sources = 0

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Record]:
        exact = (
            item.provider,
            item.capability,
            str(item.options.get("query") or ""),
            str(item.options.get("league") or ""),
            str(item.options.get("matchday") or ""),
        )
        if exact in self.pages:
            return self.pages[exact]
        return self.pages.get((item.provider, item.capability), [])

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        self.calls.append(item)
        self.sources += 1
        return [Pick(self.sources - 1, row) for row in self._page(item)[:size]]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        self.calls.extend(items)
        groups = []
        for item in items:
            self.sources += 1
            groups.append([Pick(self.sources - 1, row) for row in self._page(item)[:size]])
        return groups


def _route(question: str) -> EntertainmentRoute:
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


# --------------------------------------------------------------------- described work

COLLEGE_SERIES = (
    "A Canadian comedy series is set around a night-shift crew at an invented "
    "marine hospital in Tasmania. Which entry number does the television catalog "
    "assign it?"
)


def test_a_described_setting_names_the_series_without_a_title() -> None:
    route = _route(COLLEGE_SERIES)
    assert route.medium == "television" and route.target is None
    assert route.calls[0].provider == "wikipedia"


def test_an_institution_in_the_setting_does_not_turn_the_request_into_a_directory() -> None:
    # The college in the description is scenery, not the subject: the dispatch
    # must still read a television record request.
    route = dispatch(COLLEGE_SERIES)
    assert route is not None and route.calls
    assert route.calls[0].provider == "wikipedia"
    assert route.calls[0].capability == "pages.search"


COLLEGE_PAGES: dict[tuple[str, ...], list[Record]] = {
    ("wikipedia", "pages.search"): [
        record(
            "document",
            "wikipedia:page/21",
            "Dock Nine",
            summary="Dock Nine is a Canadian comedy television series set in a marine "
            "hospital in Tasmania.",
        ),
        record(
            "document",
            "wikipedia:page/22",
            "Tasmania",
            summary="Tasmania is an island state of Australia.",
        ),
    ],
    ("tvmaze", "shows.search"): [
        record(
            "entity",
            "tvmaze:show/31",
            "Dock Nine",
            id=31,
            genres=["Comedy"],
            summary="A night-shift crew work at an invented marine hospital in Tasmania.",
        ),
        record(
            "entity",
            "tvmaze:show/32",
            "Dock Nine: Night Shift",
            id=32,
            genres=["Talk Show"],
            summary="A discussion programme.",
        ),
    ],
}


async def test_the_described_series_is_kept_and_its_catalog_entry_cited() -> None:
    route = _route(COLLEGE_SERIES)
    run = StubRun(COLLEGE_PAGES, question=COLLEGE_SERIES)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["tvmaze:show/31"]
    assert rows[0].fields["genres"].value == ["Comedy"]


# --------------------------------------------------------------------- team by place

CITY_CLUB = (
    "An NHL club playing out of an arena on Kestrel Street in Riverton — which "
    "one, and what numeric team ID and franchise ID do the league's records give it?"
)


def test_a_city_ahead_of_a_dash_identifies_the_club() -> None:
    route = _route(CITY_CLUB)
    assert route.medium == "nhl"
    assert route.city == "Riverton"
    # A ground is named, never filed: "Kestrel Street" is not a club.
    assert route.venue is None and route.target != "Kestrel Street"


CITY_PAGES: dict[tuple[str, ...], list[Record]] = {
    ("nhl", "teams.search"): [
        record("entity", "nhl:team/70", "Riverton Beacons", id=70, franchise_id=70),
        record("entity", "nhl:team/71", "Harbor City Owls", id=71, franchise_id=71),
    ]
}


async def test_the_club_named_for_the_city_is_the_only_match() -> None:
    route = _route(CITY_CLUB)
    run = StubRun(CITY_PAGES, question=CITY_CLUB)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["nhl:team/70"]


# --------------------------------------------------------------------- final home game

TITLE_RUN = (
    "TSV Hafenstadt's last home game of their unbeaten 2018-19 title run fell on "
    "the final matchday — who were the visitors, and what match ID and kickoff "
    "timestamp does the record show?"
)


def test_a_possessive_club_and_home_game_survive_a_league_less_final_round() -> None:
    route = _route(TITLE_RUN)
    assert route.medium == "bundesliga"
    assert route.target == "TSV Hafenstadt"
    assert route.side == "home" and route.season == 2018
    # No league is named, so the club itself has to choose one from the feed.
    assert sorted(call.options["league"] for call in route.calls) == ["bl1", "bl2", "bl3"]
    assert {call.options["matchday"] for call in route.calls} == {34, 38}
    assert route.matchday is None


FIXTURE_PAGES: dict[tuple[str, ...], list[Record]] = {
    ("openliga", "matches.matchday", "", "bl1", "34"): [
        record(
            "event",
            "openliga:match/900",
            "TSV Hafenstadt vs SC Nordhafen",
            match_id=900,
            home_team="TSV Hafenstadt",
            away_team="SC Nordhafen",
            matchday=34,
            kickoff_utc="2019-05-18T13:30:00",
        )
    ],
    ("openliga", "matches.matchday", "", "bl2", "34"): [
        record(
            "event",
            "openliga:match/901",
            "FC Silberbach vs VfL Talheim",
            match_id=901,
            home_team="FC Silberbach",
            away_team="VfL Talheim",
            matchday=34,
            kickoff_utc="2019-05-19T13:30:00",
        )
    ],
    ("openliga", "matches.matchday", "", "bl3", "38"): [
        record(
            "event",
            "openliga:match/902",
            "SpVgg Ostheim vs TSG Westfeld",
            match_id=902,
            home_team="SpVgg Ostheim",
            away_team="TSG Westfeld",
            matchday=38,
            kickoff_utc="2019-05-18T11:30:00",
        )
    ],
}


async def test_only_the_league_whose_final_round_carries_the_club_answers() -> None:
    route = _route(TITLE_RUN)
    run = StubRun(FIXTURE_PAGES, question=TITLE_RUN)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["openliga:match/900"]
    assert rows[0].fields["away_team"].value == "SC Nordhafen"


def test_a_named_league_still_asks_for_one_round() -> None:
    question = (
        "TSV Hafenstadt's last home game of their unbeaten 2018-19 Bundesliga title "
        "run fell on the final matchday — who were the visitors?"
    )
    route = _route(question)
    assert route.side == "home" and route.target == "TSV Hafenstadt"
    assert [call.options for call in route.calls] == [
        {"league": "bl1", "season": 2018, "matchday": 34}
    ]


def test_an_unnamed_league_without_a_club_is_not_invented() -> None:
    question = "The last home game of the 2018-19 title run fell on the final matchday."
    route = interpret(question)
    assert not (isinstance(route, EntertainmentRoute) and route.medium == "bundesliga")


def test_a_season_still_in_progress_is_not_given_a_final_round() -> None:
    question = (
        "TSV Hafenstadt's last home game of the 2018-19 season so far — who were the "
        "visitors, and what kickoff timestamp does the record show?"
    )
    route = interpret(question)
    assert not (isinstance(route, EntertainmentRoute) and route.medium == "bundesliga")


def test_a_named_other_competition_stays_out_of_the_german_feed() -> None:
    question = (
        "Withington Rovers' last home game of their unbeaten 2018-19 Premier League "
        "title run fell on the final matchday — who were the visitors?"
    )
    route = interpret(question)
    assert not (isinstance(route, EntertainmentRoute) and route.medium == "bundesliga")


def test_other_sports_and_unrelated_final_rounds_do_not_request_football_data():
    for question in (
        "When was the final matchday of the 2022 baseball season in Boston?",
        "Which entries reached the final round of the 2022 Edinburgh competition?",
    ):
        route = interpret(question)
        assert route is None or all(c.provider != "openliga" for c in route.calls)
