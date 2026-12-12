"""Routing and publisher-validated selection for entertainment identification.

The executable cases are validated against the installed registry, so an option
rename fails here. Selection cases use ordinary wording with subjects that are
not the benchmark's: the module checks names against publisher records, not
question phrasing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.entertainment import (
    EntertainmentRoute,
    collect,
    interpret,
    research_route,
    wants_suggestion,
)
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    gateway = HttpGateway(
        Settings(env="development"),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        yield ProviderRegistry(build_adapters(Settings(env="development"), gateway))
    finally:
        asyncio.run(gateway.close())


def record(kind: str, identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind=kind, title=title, facts=facts)


class StubRun:
    """Just enough of Run: one page per registered call, and coverage notes."""

    def __init__(
        self,
        pages: dict[tuple[str, str], list[Record]],
        *,
        question: str = "",
        limit: int = 10,
        report: object | None = None,
    ) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=limit, question=question)
        self.report = report if report is not None else SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return self._page(item)[:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [self._page(item)[:size] for item in items]


def _route(question: str, suggestion: str | None = None) -> EntertainmentRoute:
    route = interpret(question, suggestion=suggestion)
    assert isinstance(route, EntertainmentRoute), question
    return route


# --------------------------------------------------------------------------- routing

SHOW = (
    "Which sitcom follows a team of office employees at a paper company "
    "and what entry number does the TV catalog assign it?"
)
SHOW_PROPOSAL = "The Office"


def test_described_show_is_only_answered_with_a_proposal(registry: ProviderRegistry) -> None:
    assert wants_suggestion(SHOW)
    missing = _route(SHOW)
    assert missing.clarify and "show title" in missing.clarify and not missing.calls

    route = _route(SHOW, SHOW_PROPOSAL)
    registry.validate(route.calls[0])
    assert route.calls[0].provider == "tvmaze"
    assert route.calls[0].options["query"] == SHOW_PROPOSAL

    named = (
        "Which sitcom follows the staff of a paper company? The show is called "
        "'The Office' and what entry number does the catalogue give it?"
    )
    assert not wants_suggestion(named)
    assert interpret(named) is None


def test_direct_music_question_names_the_artist_without_a_proposal(
    registry: ProviderRegistry,
) -> None:
    question = (
        "What permanent artist identifier does the open music encyclopedia register "
        "for Portishead, and what is the address of the band's page there?"
    )
    assert not wants_suggestion(question)
    route = _route(question)
    registry.validate(route.calls[0])
    assert route.calls[0].provider == "musicbrainz"
    assert route.calls[0].options["query"] == "Portishead"


def test_described_artist_uses_a_proposal_and_keeps_it_a_query(
    registry: ProviderRegistry,
) -> None:
    question = (
        "The Berlin electronic duo behind 'Autobahn' has an entry in the open music "
        "encyclopedia. What permanent artist identifier is registered for it?"
    )
    assert wants_suggestion(question)
    route = _route(question)
    assert route.clarify and "artist" in route.clarify
    proposed = _route(question, "Neu")
    registry.validate(proposed.calls[0])
    assert proposed.calls[0].options["query"] == "Neu"


def test_mlb_identification_keeps_season_and_named_park(registry: ProviderRegistry) -> None:
    named = _route(
        "In the 2024 Major League Baseball season, which division did the Seattle "
        "Mariners compete in, and what numeric team identifier do the records assign them?"
    )
    registry.validate(named.calls[0])
    assert named.calls[0].provider == "mlb-stats"
    assert named.calls[0].options == {"query": "Seattle Mariners", "season": 2024}

    parked = _route(
        "Which Major League Baseball club calls Fenway Park its home park, and which "
        "division and numeric team identifier do the league's 2024 records list for it?"
    )
    registry.validate(parked.calls[0])
    assert parked.venue == "Fenway Park" and parked.season == 2024
    assert "query" not in parked.calls[0].options


def test_nhl_identification_uses_the_named_city(registry: ProviderRegistry) -> None:
    route = _route(
        "Which NHL franchise plays its home games in an arena on Woodward Avenue in "
        "Detroit, and what numeric team identifier and composite record identifier "
        "do the league's records assign it?"
    )
    registry.validate(route.calls[0])
    assert route.calls[0].provider == "nhl"
    assert route.calls[0].options == {"query": "Detroit"}
    assert route.city == "Detroit"


def test_final_matchday_is_reduced_to_a_fixture_query(registry: ProviderRegistry) -> None:
    home = _route(
        "On the final matchday of the 2022-23 Bundesliga season, Borussia Dortmund "
        "hosted their last home fixture. Which club were the visitors?"
    )
    registry.validate(home.calls[0])
    assert home.calls[0].provider == "openliga"
    assert home.calls[0].options == {"league": "bl1", "season": 2022, "matchday": 34}
    assert home.side == "home" and home.target == "Borussia Dortmund"

    away = _route(
        "Bayern Munich closed the 2022-23 Bundesliga season away from home on the "
        "final matchday. Which club hosted them that day?"
    )
    registry.validate(away.calls[0])
    assert away.side == "away"


@pytest.mark.parametrize(
    "question",
    (
        "Which network aired the TV show The Bear?",
        "Where is the band Radiohead from?",
        "What album is 'Yesterday' on?",
        "Who sings the song 'Blinding Lights'?",
        "Who are the members of the band Radiohead?",
        "List the NHL teams.",
        "Which MLB team does Shohei Ohtani play for?",
        "Premier League fixtures this weekend",
        "What entry number does the library catalogue assign this book?",
        "What is the artist identifier for the sculpture in the museum catalogue?",
        "Which company owns the arena in Boston?",
        "What is the address of the company's page there?",
    ),
)
def test_other_requests_stay_with_the_existing_rules(question: str) -> None:
    assert interpret(question) is None


@pytest.mark.parametrize(
    ("question", "suggestion"),
    (
        (SHOW, SHOW_PROPOSAL),
        (
            "The Swedish 1970s pop quartet behind 'Dancing Queen' has an entry in the "
            "open music encyclopedia. What permanent artist identifier is registered for it?",
            "ABBA",
        ),
        (
            "What permanent artist identifier does the open music encyclopedia register "
            "for Radiohead, and what is the address of the band's page there?",
            None,
        ),
        (
            "In the 2024 Major League Baseball season, which division did the Baltimore "
            "Orioles compete in, and what numeric team identifier do the records assign them?",
            None,
        ),
        (
            "On the final matchday of the 2023-24 Bundesliga season, Bayer 04 Leverkusen "
            "hosted the last home fixture of their campaign. Which club were the visitors?",
            None,
        ),
    ),
)
def test_route_outcome_is_exactly_one_of_calls_or_messages(
    question: str, suggestion: str | None
) -> None:
    route = _route(question, suggestion)
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1


# --------------------------------------------------------------------------- selection

SHOW_PAGE = (
    "tvmaze",
    "shows.search",
)


async def test_proposed_title_is_matched_against_the_publisher_records() -> None:
    run = StubRun(
        {
            SHOW_PAGE: [
                record("entity", "tvmaze:show/526", "The Office", **{"id": 526}),
                record("entity", "tvmaze:show/1", "Office Hours", **{"id": 1}),
                record("entity", "tvmaze:show/2", "The Officer", **{"id": 2}),
            ]
        },
        question=SHOW,
    )
    rows = await collect(run, _route(SHOW, "The Office"))
    assert [row.key for row in rows] == ["tvmaze:show/526"]
    assert rows[0].fields["facts.id"].value == 526


async def test_a_failed_publisher_call_is_not_reported_as_no_match() -> None:
    failed = SimpleNamespace(status="error", error=SimpleNamespace(code="deadline_exceeded"))
    run = StubRun(
        {SHOW_PAGE: []},
        question=SHOW,
        report=SimpleNamespace(sources=[failed]),
    )
    rows = await collect(run, _route(SHOW, SHOW_PROPOSAL))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True
    assert "failed" in run.notes[-1][0] and "deadline_exceeded" in run.notes[-1][0]


async def test_a_proposal_the_publisher_does_not_carry_returns_no_row() -> None:
    run = StubRun(
        {
            SHOW_PAGE: [
                record("entity", "tvmaze:show/1", "Office Hours", **{"id": 1}),
            ]
        },
        question=SHOW,
    )
    rows = await collect(run, _route(SHOW, "Paper Company"))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True
    assert "Paper Company" in run.notes[-1][0]


async def test_publisher_description_breaks_a_shared_artist_name() -> None:
    question = (
        "The Berlin electronic duo behind 'Autobahn' has an entry in the open music "
        "encyclopedia. What permanent artist identifier is registered for it?"
    )
    run = StubRun(
        {
            ("musicbrainz", "artists.search"): [
                record(
                    "entity",
                    "musicbrainz:artist/a",
                    "Neu",
                    summary="Berlin electronic duo",
                    artist_type="Group",
                    country="DE",
                    tags=["electronic", "krautrock"],
                ),
                record(
                    "entity",
                    "musicbrainz:artist/b",
                    "Neu",
                    summary="Parisian church choir",
                    artist_type="Choir",
                    country="Paris",
                    tags=[],
                ),
                record("entity", "musicbrainz:artist/c", "Neu Musik", artist_type="Group"),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question, "Neu"))
    assert [row.key for row in rows] == ["musicbrainz:artist/a"]
    assert rows[0].fields["summary"].value == "Berlin electronic duo"


async def test_direct_artist_returns_the_identifier_and_page_address() -> None:
    question = (
        "What permanent artist identifier does the open music encyclopedia register "
        "for Portishead, and what is the address of the band's page there?"
    )
    mbid = "8f6bd1e4-fbe1-4f50-aa9b-94c450ec0a11"
    page = f"https://musicbrainz.org/artist/{mbid}"
    run = StubRun(
        {
            ("musicbrainz", "artists.search"): [
                Record(
                    id=f"musicbrainz:artist/{mbid}",
                    kind="entity",
                    title="Portishead",
                    url=page,
                    identifiers={"mbid": mbid},
                    facts={"summary": "English band"},
                )
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == [f"musicbrainz:artist/{mbid}"]
    assert rows[0].fields["url"].value == page


async def test_home_park_selects_one_club_from_the_directory() -> None:
    question = (
        "Which Major League Baseball club calls Fenway Park its home park, and which "
        "division and numeric team identifier do the league's 2024 records list for it?"
    )
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record(
                    "entity",
                    "mlb-stats:team/111",
                    "Boston Red Sox",
                    **{
                        "id": 111,
                        "division": "American League East",
                        "venue": "Fenway Park",
                        "location": "Boston",
                        "season": 2024,
                    },
                ),
                record(
                    "entity",
                    "mlb-stats:team/147",
                    "New York Yankees",
                    **{
                        "id": 147,
                        "division": "American League East",
                        "venue": "Yankee Stadium",
                        "location": "New York",
                        "season": 2024,
                    },
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == ["mlb-stats:team/111"]
    assert rows[0].fields["division"].value == "American League East"


async def test_directory_result_is_narrowed_to_the_named_club() -> None:
    question = (
        "In the 2024 Major League Baseball season, which division did the Seattle "
        "Mariners compete in, and what numeric team identifier do the records assign them?"
    )
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record(
                    "entity",
                    "mlb-stats:team/136",
                    "Seattle Mariners",
                    **{"id": 136, "division": "American League West"},
                ),
                record(
                    "entity",
                    "mlb-stats:team/137",
                    "San Francisco Giants",
                    **{"id": 137, "division": "National League West"},
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == ["mlb-stats:team/136"]


async def test_named_city_selects_the_club_and_keeps_its_composite_id() -> None:
    question = (
        "Which NHL franchise plays its home games in an arena on Woodward Avenue in "
        "Detroit, and what numeric team identifier and composite record identifier "
        "do the league's records assign it?"
    )
    run = StubRun(
        {
            ("nhl", "teams.search"): [
                record(
                    "entity",
                    "nhl:team/17",
                    "Detroit Red Wings",
                    **{"id": 17, "franchise_id": 11},
                ),
                record(
                    "entity",
                    "nhl:team/6",
                    "Boston Bruins",
                    **{"id": 6, "franchise_id": 6},
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == ["nhl:team/17"]
    assert rows[0].fields["franchise_id"].value == 11


async def test_final_matchday_home_fixture_names_the_visitor() -> None:
    question = (
        "On the final matchday of the 2022-23 Bundesliga season, Borussia Dortmund "
        "hosted their last home fixture. Which club were the visitors, and what match "
        "identifier and kickoff timestamp does the fixture record show?"
    )
    run = StubRun(
        {
            ("openliga", "matches.matchday"): [
                record(
                    "event",
                    "openliga:match/1",
                    "Borussia Dortmund vs 1. FSV Mainz 05",
                    **{
                        "match_id": 1,
                        "home_team": "Borussia Dortmund",
                        "away_team": "1. FSV Mainz 05",
                        "kickoff_utc": "2023-05-27T13:30:00Z",
                        "matchday": 34,
                    },
                ),
                record(
                    "event",
                    "openliga:match/2",
                    "1. FC Koln vs FC Bayern Munchen",
                    **{
                        "match_id": 2,
                        "home_team": "1. FC Koln",
                        "away_team": "FC Bayern Munchen",
                        "kickoff_utc": "2023-05-27T13:30:00Z",
                        "matchday": 34,
                    },
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == ["openliga:match/1"]
    assert rows[0].fields["away_team"].value == "1. FSV Mainz 05"
    assert rows[0].fields["kickoff_utc"].value == "2023-05-27T13:30:00Z"


async def test_final_matchday_away_fixture_matches_a_translated_city_word() -> None:
    question = (
        "Bayern Munich closed the 2022-23 Bundesliga season away from home on the final "
        "matchday. Which club hosted them that day?"
    )
    run = StubRun(
        {
            ("openliga", "matches.matchday"): [
                record(
                    "event",
                    "openliga:match/2",
                    "1. FC Koln vs FC Bayern Munchen",
                    **{
                        "match_id": 2,
                        "home_team": "1. FC Koln",
                        "away_team": "FC Bayern Munchen",
                        "kickoff_utc": "2023-05-27T13:30:00Z",
                        "matchday": 34,
                    },
                ),
                record(
                    "event",
                    "openliga:match/3",
                    "VfL Bochum vs Bayer 04 Leverkusen",
                    **{
                        "match_id": 3,
                        "home_team": "VfL Bochum",
                        "away_team": "Bayer 04 Leverkusen",
                        "kickoff_utc": "2023-05-27T13:30:00Z",
                        "matchday": 34,
                    },
                ),
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert [row.key for row in rows] == ["openliga:match/2"]
    assert rows[0].fields["home_team"].value == "1. FC Koln"


async def test_a_missing_fixture_is_reported_rather_than_returned() -> None:
    question = (
        "On the final matchday of the 2022-23 Bundesliga season, Borussia Dortmund "
        "hosted their last home fixture. Which club were the visitors?"
    )
    run = StubRun(
        {
            ("openliga", "matches.matchday"): [
                record(
                    "event",
                    "openliga:match/2",
                    "1. FC Koln vs FC Bayern Munchen",
                    **{
                        "match_id": 2,
                        "home_team": "1. FC Koln",
                        "away_team": "FC Bayern Munchen",
                        "kickoff_utc": "2023-05-27T13:30:00Z",
                        "matchday": 34,
                    },
                )
            ]
        },
        question=question,
    )
    rows = await collect(run, _route(question))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True and "Dortmund" in run.notes[-1][0]


async def test_collect_requires_the_typed_route() -> None:
    with pytest.raises(TypeError):
        await collect(StubRun({}), Route(clarify="Which title?"))


def test_interpret_returns_typed_routes() -> None:
    route = interpret(SHOW, suggestion="The Office")
    assert isinstance(route, EntertainmentRoute)
    assert route.medium == "television"


async def test_character_biography_cannot_outscore_the_ensemble_sitcom():
    question = (
        "Which ensemble sitcom follows orchestra students and their conductor "
        "in a remote mountain conservatory?"
    )
    run = StubRun(
        {
            ("wikipedia", "pages.search"): [
                record(
                    "document",
                    "wikipedia:1",
                    "Zoe",
                    summary="Zoe is a fictional character in a television series about orchestra "
                    "students and their conductor in a remote mountain conservatory.",
                ),
                record(
                    "document",
                    "wikipedia:2",
                    "Valley (TV series)",
                    summary="Valley is about orchestra students in a mountain conservatory.",
                ),
            ],
            ("tvmaze", "shows.search"): [
                record(
                    "entity",
                    "tvmaze:123",
                    "Valley",
                    summary="At the conservatory, the orchestra students are up to trouble.",
                )
            ],
        },
        question=question,
    )
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["tvmaze:123"]
    assert rows[0].fields["reference_title"].record_id == "wikipedia:2"


@pytest.mark.parametrize("release_year", ["2001", "1999"])
async def test_dated_work_credit_requires_the_requested_release_year(release_year):
    question = "Which American jazz band released River Boats in 2001? Give the style tags."
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute)
    run = StubRun(
        {
            ("wikipedia", "pages.search"): [
                record(
                    "document",
                    "wikipedia:1",
                    "River Boats Tour",
                    summary="The River Boats Tour was the American jazz band's 2001 tour.",
                ),
                record(
                    "document",
                    "wikipedia:2",
                    "River Boats (album)",
                    summary="River Boats is the second album by the American jazz band "
                    f"Dream Lane, released on April 2, {release_year}.",
                ),
            ],
            ("musicbrainz", "artists.search"): [
                record(
                    "entity",
                    "artist:22",
                    "Dream Lane",
                    tags=["jazz", "american"],
                    artist_type="Group",
                )
            ],
        },
        question=question,
    )
    rows = await collect(run, route)
    if release_year == "2001":
        assert [r.key for r in rows] == ["artist:22"]
        assert rows[0].fields["reference_title"].record_id == "wikipedia:2"
    else:
        assert not rows
