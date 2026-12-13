"""Unfamiliar wording for media subjects, with invented subjects.

Each case states the question the way a person would and supplies the publisher
pages a real lookup would return. The module has to find the subject from the
wording alone and refuse when the publishers do not bear the wording out.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents.entertainment import (
    EntertainmentRoute,
    _credited_act,
    _search_queries,
    collect,
    interpret,
    research_route,
)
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


def _route(question: str) -> EntertainmentRoute:
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


# ------------------------------------------------------------------ search queries


def test_a_title_keeps_its_accents_and_the_catalog_name_is_not_searched() -> None:
    question = (
        "Which Faroese folk duo released the 2003 album Ljóðið úr Skarði, "
        "and what is its MusicBrainz artist ID?"
    )
    (first, *_) = _search_queries(question)
    words = first.split()
    assert "ljóðið" in words and "skarði" in words
    assert "musicbrainz" not in words


def test_a_sport_word_stays_in_a_description_search() -> None:
    question = (
        "Which sitcom follows a retired rugby referee who coaches a village hockey team "
        "and what is its TVMaze id?"
    )
    queries = _search_queries(question)
    assert queries and {"rugby", "hockey", "referee"} <= set(queries[0].split())
    assert all("tvmaze" not in query for query in queries)


def test_a_long_description_gets_narrower_and_looser_queries_in_order() -> None:
    question = (
        "Which TV series follows lighthouse keepers, salvage divers, and cartographers "
        "across a drowned archipelago? Give the catalog entry."
    )
    queries = _search_queries(question)
    assert len(queries) >= 2 and len(set(queries)) == len(queries)
    assert " OR " not in queries[0] and len(queries[0].split()) <= 8
    assert " OR " in queries[-1]


def test_a_short_description_adds_no_redundant_looser_query() -> None:
    queries = _search_queries("Which series follows a lighthouse keeper named Malik?")
    assert len(queries) == 1


# ------------------------------------------------------------------ television

SHOW = (
    "Which TV drama follows a cheesemonger whose cave collapses into a smugglers' tunnel "
    "beneath a Basque village, and what are its first two genres on TVMaze?"
)


def _show_pages(intro: str, summary: str, *, later: bool = False) -> dict:
    pages = {
        ("wikipedia", "pages.search", ""): [
            record("document", "wikipedia:1", "Cave Season 2", summary="The second season aired."),
            record("document", "wikipedia:2", "Cave (TV series)", summary=intro),
            record(
                "document",
                "wikipedia:3",
                "Pilot (Cave)",
                summary='"Pilot" is the series premiere of the television series Cave.',
            ),
        ],
        ("tvmaze", "shows.search", "Cave"): [
            record(
                "entity",
                "tvmaze:show/7",
                "Cave",
                genres=["Drama", "Crime"],
                summary=summary,
            )
        ],
    }
    return pages


async def test_a_plot_detail_only_the_catalog_states_identifies_the_series() -> None:
    # The encyclopedia introduction says nothing of the cave; its full text and the
    # TV catalog summary do. The catalog summary is what binds the wording.
    pages = _show_pages(
        "Cave is a Spanish drama television series created by Ana Ruiz.",
        "A cheesemonger's cave collapses into a smugglers' tunnel beneath a Basque village.",
    )
    run = StubRun(pages, SHOW)
    rows = await collect(run, _route(SHOW))
    assert [row.key for row in rows] == ["tvmaze:show/7"]
    assert rows[0].fields["reference_title"].record_id == "wikipedia:2"
    # Episode and season pages only nominate nothing: the catalog is asked about the series.
    asked = [c.options["query"] for c in run.calls if c.provider == "tvmaze"]
    assert asked == ["Cave"]


async def test_a_catalog_summary_without_the_wording_is_not_an_answer() -> None:
    pages = _show_pages(
        "Cave is a Spanish drama television series created by Ana Ruiz.",
        "Two sisters inherit a bakery.",
    )
    run = StubRun(pages, SHOW)
    assert await collect(run, _route(SHOW)) == []
    assert run.notes[-1][1] is True


async def test_a_later_looser_search_nominates_the_series_when_the_first_does_not() -> None:
    route = _route(SHOW)
    assert route.queries
    first = str(route.calls[0].options["query"])
    pages = _show_pages(
        "Cave is a Spanish drama television series created by Ana Ruiz.",
        "A cheesemonger's cave collapses into a smugglers' tunnel beneath a Basque village.",
    )
    # Only the last, ranked query finds a page; earlier ones find an unrelated series.
    pages[("wikipedia", "pages.search", first)] = [
        record(
            "document",
            "wikipedia:9",
            "Other (TV series)",
            summary="Other is an American television series about a bakery.",
        )
    ]
    pages[("tvmaze", "shows.search", "Other")] = [
        record("entity", "tvmaze:show/8", "Other", summary="A bakery opens in a small town.")
    ]
    run = StubRun(pages, SHOW)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["tvmaze:show/7"]
    searches = [c for c in run.calls if c.provider == "wikipedia"]
    assert len(searches) >= 2


# ------------------------------------------------------------------ music


@pytest.mark.parametrize(
    ("intro", "expected"),
    [
        (
            "Harbour Lights is the third studio album by Canadian folk duo Marlow Reed, "
            "released on 3 March 2008.",
            "Marlow Reed",
        ),
        ("Static Bloom is a 1984 album by the American rock band the Aurora Set.", "Aurora Set"),
        (
            'Paper Boats (Icelandic pronunciation: [x]; "Boats") is the debut album by '
            "Icelandic singer-songwriter Gudrun Aldís. It was released in 2011.",
            "Gudrun Aldís",
        ),
        (
            "Neon Orchard is a single by Florence and the Lantern, released in 2015.",
            "Florence and the Lantern",
        ),
        ("Night Shift is the eighth album by British producer Kel-9.", "Kel-9"),
    ],
)
def test_the_credited_act_is_read_from_the_end_of_the_credit(intro: str, expected: str) -> None:
    assert _credited_act(intro) == expected


def test_a_work_without_a_credit_names_no_act() -> None:
    assert _credited_act("Harbour Lights is a lighthouse on the northern coast.") is None


ALBUM = (
    "Which Canadian folk duo recorded the 2008 album Harbour Lights, and what is its "
    "MusicBrainz artist ID?"
)


def _album_pages(year: str = "2008", *, other: bool = False) -> dict:
    pages = {
        ("wikipedia", "pages.search", ""): [
            record(
                "document",
                "wikipedia:1",
                "Harbour Lights (album)",
                summary="Harbour Lights is the third studio album by Canadian folk duo "
                f"Marlow Reed, released on 3 March {year}.",
            ),
            record(
                "document",
                "wikipedia:2",
                "Harbour Lights Tour",
                summary="The Harbour Lights Tour was a 2008 concert tour.",
            ),
        ],
        ("musicbrainz", "artists.search", "Marlow Reed"): [
            record("entity", "mb:artist/1", "Marlow Reed", tags=["folk"], artist_type="Group"),
            record("entity", "mb:artist/2", "Marlowe Reed", tags=["pop"], artist_type="Person"),
        ],
    }
    if other:
        pages[("wikipedia", "pages.search", "")].append(
            record(
                "document",
                "wikipedia:3",
                "Harbour Lights (song)",
                summary="Harbour Lights is a song by American singer Dana Pike, released in 2008.",
            )
        )
    return pages


async def test_a_titled_dated_album_is_answered_by_its_credited_act() -> None:
    run = StubRun(_album_pages(), ALBUM)
    rows = await collect(run, _route(ALBUM))
    assert [row.key for row in rows] == ["mb:artist/1"]
    assert rows[0].fields["reference_title"].record_id == "wikipedia:1"
    assert any("credited" in note for note, _ in run.notes)


async def test_a_release_from_another_year_is_not_a_credit() -> None:
    run = StubRun(_album_pages("1999"), ALBUM)
    assert await collect(run, _route(ALBUM)) == []


async def test_two_acts_credited_for_one_title_and_year_are_not_guessed() -> None:
    run = StubRun(_album_pages(other=True), ALBUM)
    assert await collect(run, _route(ALBUM)) == []
    assert run.notes[-1][1] is True


async def test_an_accented_title_is_matched_through_the_search_and_the_page() -> None:
    question = (
        "Which Faroese folk duo released the 2003 album Ljóðið úr Skarði, "
        "and what is its MusicBrainz artist ID?"
    )
    route = _route(question)
    assert "ljóðið" in str(route.calls[0].options["query"])
    pages = {
        ("wikipedia", "pages.search", ""): [
            record(
                "document",
                "wikipedia:1",
                "Ljóðið úr Skarði",
                summary="Ljóðið úr Skarði is the second studio album by Faroese folk duo "
                "Tvey Vindar, released on 2 May 2003.",
            )
        ],
        ("musicbrainz", "artists.search", "Tvey Vindar"): [
            record("entity", "mb:artist/5", "Tvey Vindar", tags=["folk"], artist_type="Group")
        ],
    }
    rows = await collect(StubRun(pages, question), route)
    assert [row.key for row in rows] == ["mb:artist/5"]


# ------------------------------------------------------------------ football fixtures


def _fixtures() -> list[Record]:
    return [
        record(
            "event",
            "openliga:match/1",
            "FC Seestadt vs SV Waldau",
            match_id=1,
            home_team="FC Seestadt",
            away_team="SV Waldau",
            kickoff_utc="2019-09-14T13:30:00Z",
            matchday=6,
        ),
        record(
            "event",
            "openliga:match/2",
            "TuS Bergheim vs Rotbach 09",
            match_id=2,
            home_team="TuS Bergheim",
            away_team="Rotbach 09",
            kickoff_utc="2019-09-14T13:30:00Z",
            matchday=6,
        ),
    ]


@pytest.mark.parametrize(
    "question",
    [
        "When did the Bundesliga matchday-6 game between FC Seestadt and SV Waldau kick off "
        "in 2019/20?",
        "When did the sixth matchday of the 2019/20 Bundesliga see FC Seestadt meet SV Waldau?",
    ],
)
async def test_a_matchday_written_with_a_hyphen_or_in_words_is_read(question: str) -> None:
    route = _route(question)
    assert route.matchday == 6 and route.season == 2019
    assert route.target == "FC Seestadt" and route.opponent == "SV Waldau"
    rows = await collect(
        StubRun({("openliga", "matches.matchday", ""): _fixtures()}, question), route
    )
    assert [row.key for row in rows] == ["openliga:match/1"]


async def test_a_second_club_that_does_not_play_the_first_refutes_the_premise() -> None:
    question = "When did FC Seestadt face Rotbach 09 on matchday 6 of the 2019/20 Bundesliga?"
    route = _route(question)
    run = StubRun({("openliga", "matches.matchday", ""): _fixtures()}, question)
    assert await collect(run, route) == []
    message, incomplete = run.notes[-1]
    assert incomplete and "SV Waldau" in message and "Rotbach 09" in message


# ------------------------------------------------------------------ clubs by city


async def test_a_city_alone_names_one_club_but_says_the_rest_was_not_checked() -> None:
    question = "What team ID does the NHL stats service use for Calgary's club?"
    route = interpret(question)
    assert isinstance(route, EntertainmentRoute) and route.target == "Calgary"
    pages = {
        ("nhl", "teams.search", ""): [
            record("entity", "nhl:team/20", "Calgary Flames", id=20, franchise_id=21),
        ]
    }
    run = StubRun(pages, question)
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["nhl:team/20"]
    assert any("city or nickname" in note for note, _ in run.notes)


async def test_a_city_shared_by_two_clubs_stays_a_set_of_candidates() -> None:
    question = "What team ID does the NHL stats service use for Brookfield's club?"
    route = interpret(question)
    assert isinstance(route, EntertainmentRoute)
    pages = {
        ("nhl", "teams.search", ""): [
            record("entity", "nhl:team/1", "Brookfield Owls", id=1),
            record("entity", "nhl:team/2", "Brookfield Wolves", id=2),
        ]
    }
    run = StubRun(pages, question)
    rows = await collect(run, route)
    assert len(rows) == 2
    assert all(f.confidence == "candidate" for row in rows for f in row.fields.values())
