"""Record identity, club and fixture selection for plain-English media questions.

Each case states the question as a person would and supplies the publisher
records a real lookup would return. The subjects are invented: what is checked
is the rule, not a remembered answer.
"""

from __future__ import annotations

from types import SimpleNamespace

from pergamon.intents.entertainment import EntertainmentRoute, collect, interpret, research_route
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def record(kind: str, identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind=kind, title=title, facts=facts)


class StubRun:
    """One page per call, chosen by provider, capability and query when one is registered."""

    def __init__(self, pages: dict[tuple[str, str, str], list[Record]], question: str) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=10, question=question)
        self.report = SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []
        self.calls: list[RecordCall] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        query = str(item.options.get("query") or "")
        records = self.pages.get((item.provider, item.capability, query))
        if records is None:
            records = self.pages.get((item.provider, item.capability, ""), [])
        return [Pick(0, row) for row in records]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        self.calls.append(item)
        return self._page(item)[:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        self.calls.extend(items)
        return [self._page(item)[:size] for item in items]

    def providers(self) -> list[str]:
        return [item.provider for item in self.calls]


def _route(question: str) -> EntertainmentRoute:
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


# --------------------------------------------------- a sole catalog artist of that name

BAND = (
    "Which post-punk band formed in Harlow, Essex in 1979, and what is its "
    "MusicBrainz artist page?"
)
BAND_PAGE = record(
    "entity",
    "wikipedia:glasshouse-echo",
    "Glasshouse Echo",
    summary="Glasshouse Echo are an English post-punk band formed in Harlow, Essex, in 1979.",
)


async def test_a_sole_artist_of_the_pages_name_is_cited_though_its_metadata_is_thin() -> None:
    # The catalog says only a type and a country, so the question's wording cannot
    # be read from it; the encyclopedia page is what answers the wording.
    run = StubRun(
        {
            ("wikipedia", "pages.search", ""): [BAND_PAGE],
            ("musicbrainz", "artists.search", ""): [
                record("entity", "mb:1", "Glasshouse Echo", artist_type="Group", country="GB"),
                record("entity", "mb:2", "The Glasshouse Echo Tribute", disambiguation="tribute"),
            ],
        },
        BAND,
    )
    rows = await collect(run, _route(BAND))
    assert [row.key for row in rows] == ["mb:1"]
    assert any("only one artist of that exact name" in note for note, _ in run.notes)


async def test_namesakes_of_the_pages_name_are_not_resolved_by_name_alone() -> None:
    run = StubRun(
        {
            ("wikipedia", "pages.search", ""): [BAND_PAGE],
            ("musicbrainz", "artists.search", ""): [
                record("entity", "mb:1", "Glasshouse Echo", artist_type="Group"),
                record("entity", "mb:2", "Glasshouse Echo", artist_type="Person"),
            ],
        },
        BAND,
    )
    assert await collect(run, _route(BAND)) == []


# ------------------------------------------------- a release named with its year first

RELEASE = (
    "What is the MusicBrainz artist ID of the Leeds dub-techno duo best known for "
    "the 2011 album Saltmarsh?"
)


def test_best_known_for_a_dated_album_reads_the_album_and_its_year() -> None:
    route = _route(RELEASE)
    assert route.medium == "music" and not route.clarify
    assert route.release == ("Saltmarsh", "2011")
    assert route.calls[0].provider == "wikipedia"


def test_a_title_whose_end_is_unclear_is_not_cut_short() -> None:
    question = (
        "Which Faroese folk duo is best known for the 2003 album Ljóðið úr Skarði, "
        "and what is its MusicBrainz artist ID?"
    )
    assert _route(question).release is None


async def test_the_act_credited_on_the_dated_album_page_is_the_artist() -> None:
    run = StubRun(
        {
            ("wikipedia", "pages.search", ""): [
                record(
                    "entity",
                    "wikipedia:saltmarsh",
                    "Saltmarsh (Tin Lantern album)",
                    summary=(
                        "Saltmarsh is the second studio album by English dub techno duo "
                        "Tin Lantern, released on 4 March 2011 by a small label."
                    ),
                )
            ],
            ("musicbrainz", "artists.search", ""): [
                record("entity", "mb:tin", "Tin Lantern", artist_type="Group")
            ],
        },
        RELEASE,
    )
    rows = await collect(run, _route(RELEASE))
    assert [row.key for row in rows] == ["mb:tin"]


# ---------------------------------------------- a series named by pages about its parts

SERIES = (
    "Which TV series follows the Marrows, a fictional Scottish lighthouse-keeping family? "
    "Give its TVmaze show ID and genres."
)
EPISODE = record(
    "entity",
    "wikipedia:low-tide",
    "Low Tide (Beacon Light)",
    summary=(
        '"Low Tide" is the pilot episode of the Scottish television series Beacon Light. '
        "It was written by a staff writer."
    ),
)
CHARACTER = record(
    "entity",
    "wikipedia:ada-marrow",
    "Ada Marrow",
    summary="Ada Marrow is a fictional character in the Scottish television series Beacon Light.",
)
NETWORK = record(
    "entity",
    "wikipedia:harbour-tv",
    "Harbour Television Network",
    summary="Harbour Television Network is a Scottish broadcaster.",
)
CATALOG_ENTRY = record(
    "entity",
    "tvmaze:77",
    "Beacon Light",
    summary="Beacon Light follows the Marrows, a fictional lighthouse-keeping family on a rock.",
)


async def test_a_series_named_by_its_episode_and_character_pages_is_checked() -> None:
    run = StubRun(
        {
            ("wikipedia", "pages.search", ""): [NETWORK, EPISODE, CHARACTER],
            ("tvmaze", "shows.search", "Beacon Light"): [CATALOG_ENTRY],
        },
        SERIES,
    )
    rows = await collect(run, _route(SERIES))
    assert [row.key for row in rows] == ["tvmaze:77"]
    # The network page names no series, and a title containing "Television" is not one.
    assert [c.options["query"] for c in run.calls if c.provider == "tvmaze"] == ["Beacon Light"]


async def test_a_series_named_by_its_parts_needs_the_catalog_to_bear_out_the_wording() -> None:
    other = record(
        "entity",
        "tvmaze:78",
        "Beacon Light",
        summary="A quiz show in which contestants identify ships from their horns.",
    )
    run = StubRun(
        {
            ("wikipedia", "pages.search", ""): [EPISODE, CHARACTER],
            ("tvmaze", "shows.search", "Beacon Light"): [other],
        },
        SERIES,
    )
    assert await collect(run, _route(SERIES)) == []
    assert any(incomplete for _, incomplete in run.notes)


# -------------------------------------- clubs of one name told apart by their start year

CLUBS = "What is the NHL API team ID of the Harbor City franchise that began play in 1995?"
GULLS = record("entity", "nhl:1", "Harbor City Gulls", franchise_id=1, abbreviation="HCG")
HERONS = record("entity", "nhl:2", "Harbor City Herons", franchise_id=2, abbreviation="HCH")


def _team_pages(gulls_text: str, herons_text: str) -> dict[tuple[str, str, str], list[Record]]:
    return {
        ("nhl", "teams.search", ""): [GULLS, HERONS],
        ("wikipedia", "pages.search", "Harbor City Gulls began 1995"): [
            record("entity", "w:g", "Harbor City Gulls", summary=gulls_text)
        ],
        ("wikipedia", "pages.search", "Harbor City Herons began 1995"): [
            record("entity", "w:h", "Harbor City Herons", summary=herons_text)
        ],
    }


def test_a_start_year_is_not_a_season_and_the_encyclopedia_source_is_disclosed() -> None:
    route = interpret(
        "What is the MLB Stats API team ID of the Harbor City franchise that began play in 1995?"
    )
    assert isinstance(route, EntertainmentRoute)
    assert route.started == ("began", 1995)
    assert route.season is None
    assert [c.provider for c in route.alternatives] == ["wikipedia"]


async def test_the_club_whose_page_states_the_start_year_is_chosen() -> None:
    run = StubRun(
        _team_pages(
            "The Gulls were founded in 1990 and began play in the 1995–96 season.",
            "The Herons began play in the 1968–69 season.",
        ),
        CLUBS,
    )
    route = interpret(CLUBS)
    assert isinstance(route, EntertainmentRoute)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["nhl:1"]
    assert all(fact.confidence != "candidate" for fact in rows[0].fields.values())


async def test_clubs_stay_candidates_when_no_page_states_the_year() -> None:
    run = StubRun(
        _team_pages("The Gulls play in Harbor City.", "The Herons play in Harbor City."), CLUBS
    )
    route = interpret(CLUBS)
    assert isinstance(route, EntertainmentRoute)
    rows = await collect(run, route)
    assert {row.key for row in rows} == {"nhl:1", "nhl:2"}
    assert all(fact.confidence == "candidate" for row in rows for fact in row.fields.values())


# ----------------------------------------------- a derby named instead of a club

DERBY = "In the 2019/20 Bundesliga, which stadium hosted the Lakeside Derby on matchday 7?"


def _fixture(identifier: str, home: str, away: str, **facts: object) -> Record:
    return record(
        "event",
        identifier,
        f"{home} vs {away}",
        home_team=home,
        away_team=away,
        matchday=7,
        kickoff_utc="2019-10-19T13:30:00Z",
        **facts,
    )


def _round(derby_pages: list[Record]) -> dict[tuple[str, str, str], list[Record]]:
    return {
        ("openliga", "matches.matchday", ""): [
            _fixture("m:1", "Eastfield Rangers", "Westbrook Town"),
            _fixture(
                "m:2", "Northport FC", "Southbay United", stadium="Quay Park", city="Northport"
            ),
        ],
        ("wikipedia", "pages.search", "Lakeside Derby"): derby_pages,
    }


async def test_a_derby_name_selects_the_fixture_whose_two_clubs_both_use_it() -> None:
    run = StubRun(
        _round(
            [
                record(
                    "entity",
                    "w:n",
                    "Northport FC",
                    summary="Northport FC is a club. Its main rivalry is the Lakeside Derby.",
                ),
                record(
                    "entity",
                    "w:s",
                    "Southbay United",
                    summary="Southbay United take part in the Lakeside Derby with neighbours.",
                ),
            ]
        ),
        DERBY,
    )
    route = interpret(DERBY)
    assert isinstance(route, EntertainmentRoute)
    assert [c.provider for c in route.alternatives] == ["wikipedia"]
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["m:2"]


async def test_one_club_using_the_name_is_not_a_fixture() -> None:
    run = StubRun(
        _round(
            [
                record(
                    "entity",
                    "w:n",
                    "Northport FC",
                    summary="Northport FC is a club. Its main rivalry is the Lakeside Derby.",
                )
            ]
        ),
        DERBY,
    )
    route = interpret(DERBY)
    assert isinstance(route, EntertainmentRoute)
    assert await collect(run, route) == []


async def test_a_name_that_matches_a_club_does_not_ask_the_encyclopedia() -> None:
    question = "In the 2019/20 Bundesliga, which stadium hosted Northport on matchday 7?"
    run = StubRun(_round([]), question)
    route = interpret(question)
    assert isinstance(route, EntertainmentRoute)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["m:2"]
    assert "wikipedia" not in run.providers()
