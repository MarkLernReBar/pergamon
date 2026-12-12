"""Long, context-rich media questions: routing and publisher-checked selection.

The subjects below are invented, so these cases exercise the mechanism (plot and
description retrieval, league resolution, fixture and relocation matching) rather
than any particular catalog answer. Selection cases run against a stub runner that
stands in for the gateway: nothing here reaches the network.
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


def record(kind: str, identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind=kind, title=title, facts=facts)


class StubRun:
    """Just enough of Run: one page per call, keyed by provider, capability and query."""

    def __init__(
        self,
        pages: dict[tuple[str, str, str], list[Record]],
        *,
        question: str = "",
        report: object | None = None,
    ) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=10, question=question)
        self.report = report if report is not None else SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []
        self.calls: list[RecordCall] = []
        self.sources = 0

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        query = str(item.options.get("query") or "")
        records = self.pages.get((item.provider, item.capability, query))
        if records is None:
            # A stub page registered without a query answers any query.
            records = self.pages.get((item.provider, item.capability, ""), [])
        return records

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


SERIES = (
    "A Nordic crime drama follows a detective in a frozen port town who reopens a "
    "closed case after a body is found in the harbour. Which series is it, and which "
    "genre tags does its episode guide attach to it?"
)
SERIES_PAGES: dict[tuple[str, str, str], list[Record]] = {
    (
        "wikipedia",
        "pages.search",
        "",
    ): [
        record(
            "document",
            "wikipedia:page/11",
            "Harbor Frost",
            summary="Harbor Frost is a Nordic crime drama television series set in a "
            "frozen port town.",
        ),
        record(
            "document",
            "wikipedia:page/12",
            "Harbor Frost season 1",
            summary="The first season of the Nordic crime drama series premiered in 2019.",
        ),
        record(
            "document",
            "wikipedia:page/13",
            "Port town",
            summary="A port town is a settlement where ships dock.",
        ),
    ],
    ("tvmaze", "shows.search", "Harbor Frost"): [
        record(
            "entity",
            "tvmaze:show/90",
            "Harbor Frost",
            id=90,
            genres=["Crime", "Drama", "Mystery"],
            network="Nordvision",
            summary="A detective in a frozen port town reopens a closed case after a body "
            "is found in the harbour.",
        ),
        record(
            "entity",
            "tvmaze:show/91",
            "Harbor Frost: After Hours",
            id=91,
            genres=["Talk Show"],
        ),
    ],
}


async def test_described_series_is_named_and_keeps_the_episode_guide_tags() -> None:
    route = _route(SERIES)
    assert route.medium == "television" and not route.target
    assert route.calls[0].provider == "wikipedia"
    run = StubRun(SERIES_PAGES, question=SERIES)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["tvmaze:show/90"]
    row = rows[0]
    assert row.fields["genres"].value == ["Crime", "Drama", "Mystery"]
    # The catalog row is the answer; the encyclopedia page is attribution beside it.
    assert row.fields["genres"].source == 1
    assert row.fields["reference_title"].source == 0
    assert row.fields["reference_title"].value == "Harbor Frost"


ARTIST = (
    "An Icelandic electronic duo behind the album Ninefold has an entry in the music "
    "catalog. Which artist entry represents them, and which tags describe its style?"
)
ARTIST_PAGES: dict[tuple[str, str, str], list[Record]] = {
    ("wikipedia", "pages.search", ""): [
        record(
            "document",
            "wikipedia:page/21",
            "Vela Nine",
            summary="Vela Nine are an Icelandic electronic duo formed in Reykjavik in 2004.",
        ),
        record(
            "document",
            "wikipedia:page/22",
            "Ninefold (album)",
            summary="Ninefold is the second studio album by the Icelandic electronic duo "
            "Vela Nine, released in 2007.",
        ),
        record(
            "document",
            "wikipedia:page/23",
            "Reykjavik",
            summary="Reykjavik is the capital and largest city of Iceland.",
        ),
    ],
    ("musicbrainz", "artists.search", "Vela Nine"): [
        record(
            "entity",
            "musicbrainz:artist/v1",
            "Vela Nine",
            mbid="v1",
            artist_type="Group",
            country="IS",
            disambiguation="Icelandic electronic duo",
            tags=["electronic", "ambient"],
        ),
        record(
            "entity",
            "musicbrainz:artist/v2",
            "Vela Nine",
            mbid="v2",
            artist_type="Group",
            disambiguation="Reykjavik tribute act",
            tags=[],
        ),
    ],
}


async def test_described_artist_skips_an_album_page_and_keeps_style_tags() -> None:
    route = _route(ARTIST)
    assert route.medium == "music" and route.calls[0].provider == "wikipedia"
    run = StubRun(ARTIST_PAGES, question=ARTIST)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["musicbrainz:artist/v1"]
    assert rows[0].fields["tags"].value == ["electronic", "ambient"]
    assert rows[0].fields["tags"].source == 1


async def test_a_series_page_without_shared_plot_evidence_is_not_returned() -> None:
    question = SERIES
    pages = dict(SERIES_PAGES)
    pages[("tvmaze", "shows.search", "Harbor Frost")] = [
        record(
            "entity",
            "tvmaze:show/92",
            "Harbor Frost",
            id=92,
            genres=["Comedy"],
            summary="Three friends open a bakery on a sunny island.",
        )
    ]

    run = StubRun(pages, question=question)
    rows = await collect(run, _route(question))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True


async def test_two_pages_that_answer_a_description_equally_are_not_guessed() -> None:
    question = SERIES
    pages = dict(SERIES_PAGES)
    pages[("wikipedia", "pages.search", "")] = [
        record(
            "document",
            "wikipedia:page/31",
            "Harbor Frost",
            summary="Harbor Frost is a Nordic crime drama television series set in a frozen "
            "port town.",
        ),
        record(
            "document",
            "wikipedia:page/32",
            "Harbor Thaw",
            summary="Harbor Thaw is a Nordic crime drama television series set in a frozen "
            "port town.",
        ),
    ]

    run = StubRun(pages, question=question)
    rows = await collect(run, _route(question))
    assert rows == []
    assert run.notes and "unique series description" in run.notes[-1][0]


TEAM = (
    "Which division did the Frostport Comets play in during the 2022 season, and what "
    "numeric team id does the league's team feed give them?"
)
TEAM_PAGES: dict[tuple[str, str, str], list[Record]] = {
    ("mlb-stats", "teams.search", "Frostport Comets"): [
        record(
            "entity",
            "mlb-stats:team/901",
            "Frostport Comets",
            id=901,
            division="Frontier League East",
            league="Frontier League",
            season=2022,
        )
    ],
    ("nhl", "teams.search", "Frostport Comets"): [],
}


async def test_the_directory_holding_the_club_decides_the_league() -> None:
    route = _route(TEAM)
    assert route.medium == "team" and route.target == "Frostport Comets"
    assert [c.provider for c in route.calls] == ["mlb-stats", "nhl"]
    # Only the league whose options model accepts a season is asked for one.
    assert route.calls[0].options == {"query": "Frostport Comets", "season": 2022}
    assert route.calls[1].options == {"query": "Frostport Comets"}

    run = StubRun(TEAM_PAGES, question=TEAM)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["mlb-stats:team/901"]
    assert rows[0].fields["division"].value == "Frontier League East"
    assert rows[0].fields["facts.id"].value == 901


RELOCATION = (
    "A former NHL club played only the 1947-48 season after relocating from Icepines "
    "to Frostport. Which club name does the league's team feed give it, and under what "
    "numeric id is it filed?"
)
RELOCATION_PAGES: dict[tuple[str, str, str], list[Record]] = {
    ("nhl", "teams.search", "Frostport"): [
        record(
            "entity",
            "nhl:team/501",
            "Frostport Wanderers",
            id=501,
            franchise_id=7,
            common_name="Wanderers",
        ),
        record(
            "entity",
            "nhl:team/502",
            "Frostport Miners",
            id=502,
            franchise_id=9,
            common_name="Miners",
        ),
    ],
    ("nhl", "teams.search", "Icepines"): [
        record(
            "entity",
            "nhl:team/503",
            "Icepines Senators",
            id=503,
            franchise_id=7,
            common_name="Senators",
        )
    ],
}


async def test_a_relocated_club_is_matched_by_franchise_not_by_city_alone() -> None:
    route = _route(RELOCATION)
    assert route.medium == "nhl" and route.origin == "Icepines" and route.city == "Frostport"
    assert route.season == 1947
    assert [c.options for c in route.calls] == [
        {"query": "Frostport"},
        {"query": "Icepines"},
    ]

    run = StubRun(RELOCATION_PAGES, question=RELOCATION)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["nhl:team/501"]
    assert rows[0].fields["facts.id"].value == 501


FIXTURES = [
    record(
        "event",
        "openliga:match/701",
        "TSV Bergheim vs SC Nordstadt",
        match_id=701,
        home_team="TSV Bergheim",
        away_team="SC Nordstadt",
        kickoff_utc="2021-08-20T18:30:00Z",
        matchday=5,
    ),
    record(
        "event",
        "openliga:match/702",
        "TSV Bergheim vs FC Osthafen",
        match_id=702,
        home_team="TSV Bergheim",
        away_team="FC Osthafen",
        kickoff_utc="2021-08-21T13:30:00Z",
        matchday=5,
    ),
    record(
        "event",
        "openliga:match/703",
        "VfL Sudpark vs FC Osthafen",
        match_id=703,
        home_team="VfL Sudpark",
        away_team="FC Osthafen",
        kickoff_utc="2021-08-21T13:30:00Z",
        matchday=5,
    ),
]
FIXTURE_PAGES = {("openliga", "matches.matchday", ""): FIXTURES}

OPENING = (
    "On the Friday that opened matchday 5 of the 2021-22 German Bundesliga season, one "
    "fixture kicked off at 18:30 UTC. Which two clubs met, and what kickoff timestamp is "
    "recorded for it?"
)


async def test_a_fixture_is_selected_by_weekday_and_utc_kickoff() -> None:
    route = _route(OPENING)
    assert route.medium == "bundesliga" and route.matchday == 5 and route.season == 2021
    assert route.weekday == 4 and route.kickoff == "18:30" and route.target is None

    run = StubRun(FIXTURE_PAGES, question=OPENING)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["openliga:match/701"]
    assert rows[0].fields["home_team"].value == "TSV Bergheim"
    assert rows[0].fields["away_team"].value == "SC Nordstadt"
    assert rows[0].fields["kickoff_utc"].value == "2021-08-20T18:30:00Z"


DATED = (
    "On 21 August 2021, matchday 5 of the 2021-22 German Bundesliga season included a "
    "TSV Bergheim home fixture. Who was the opponent, and what match id is recorded?"
)


async def test_a_home_fixture_is_selected_by_date_and_side() -> None:
    route = _route(DATED)
    assert route.date == "2021-08-21" and route.side == "home"
    assert route.target == "TSV Bergheim" and route.matchday == 5

    run = StubRun(FIXTURE_PAGES, question=DATED)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["openliga:match/702"]
    assert rows[0].fields["away_team"].value == "FC Osthafen"
    assert rows[0].fields["match_id"].value == 702


@pytest.mark.parametrize(
    ("question", "league", "matchday"),
    (
        (
            "On matchday 7 of the 2021-22 2. Bundesliga season, which club hosted "
            "FC Osthafen?",
            "bl2",
            7,
        ),
        (
            "Which club did TSV Bergheim host on the 5th matchday of the 2020-21 "
            "Bundesliga season?",
            "bl1",
            5,
        ),
        (
            "On the final matchday of the 2020-21 3. Liga season, FC Osthafen were at "
            "home. Which club visited them?",
            "bl3",
            38,
        ),
    ),
)
def test_matchday_and_league_are_read_from_the_wording(
    question: str, league: str, matchday: int
) -> None:
    route = _route(question)
    assert route.medium == "bundesliga"
    assert route.calls[0].options["league"] == league
    assert route.calls[0].options["matchday"] == matchday


@pytest.mark.parametrize(
    "question",
    (
        "Which museum catalogue number does the bronze sculpture have?",
        "A 2019 film follows a boxer who returns to the ring after a long absence. "
        "Which film is it?",
        "List the NHL teams.",
        "How many episodes does the Harbor Frost series have?",
        "Which network aired the Harbor Frost series?",
        "Who sings the song 'Paper Moon'?",
        "Where are the Bundesliga fixtures this weekend?",
        "What is the address of the company's page there?",
        "Which company owns the arena in Boston?",
        "Which division of Acme Holdings handled the payroll account?",
        "What album is 'Yesterday' on?",
    ),
)
def test_other_requests_keep_their_own_domain(question: str) -> None:
    assert interpret(question) is None


def test_an_inferred_name_is_only_invited_where_it_can_be_used() -> None:
    # A described artist with no name can take a proposal straight to the music
    # catalog; a described series with only an episode guide cannot, so it is
    # answered from the encyclopedia instead of asking for a guess.
    assert wants_suggestion(ARTIST)
    assert interpret(ARTIST, suggestion="Vela Nine") is not None
    assert not wants_suggestion(SERIES)
    assert not wants_suggestion(TEAM)
