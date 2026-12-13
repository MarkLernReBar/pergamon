"""Subject extraction for music, series, venue and league-framed wording.

The cases use ordinary wording with subjects that are not the receipt's: what is
checked is the rule (a named act before its gloss, a ground rather than the city
it sits in, a club rather than the league naming it), never a remembered answer.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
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
def registry() -> ProviderRegistry:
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


def _route(question: str, suggestion: str | None = None) -> EntertainmentRoute:
    route = interpret(question, suggestion=suggestion)
    assert isinstance(route, EntertainmentRoute), question
    return route


# --------------------------------------------------------------------------- music

APPOSITIVE = (
    "Sigur Rós, the Icelandic post-rock band that recorded 'Hoppipolla', has an entry "
    "in the open music encyclopedia. What permanent artist identifier does it carry?"
)


def test_act_named_before_its_appositive_is_the_subject(registry: ProviderRegistry) -> None:
    assert not wants_suggestion(APPOSITIVE)
    route = _route(APPOSITIVE)
    registry.validate(route.calls[0])
    assert route.target == "Sigur Rós"
    assert route.calls[0].provider == "musicbrainz"
    assert route.calls[0].options["query"] == "Sigur Rós"


async def test_artist_given_in_question_is_not_described_as_a_proposal() -> None:
    run = StubRun(
        {
            ("musicbrainz", "artists.search"): [
                Record(id="artist:1", kind="entity", title="Sigur Rós", facts={})
            ]
        },
        question=APPOSITIVE,
    )
    rows = await collect(run, _route(APPOSITIVE))
    assert [row.key for row in rows] == ["artist:1"]
    assert all("proposal" not in text for text, _ in run.notes)


def test_a_gloss_without_a_named_act_asks_for_the_artist() -> None:
    question = (
        "There is an Icelandic post-rock band that recorded 'Hoppipolla' and has an "
        "entry in the open music encyclopedia. What artist identifier does it carry?"
    )
    route = _route(question)
    assert route.clarify and "artist" in route.clarify
    assert route.target is None and not route.calls


# --------------------------------------------------------------------------- series

DESCRIBED = (
    "There is a Danish crime series about detectives in a cold Copenhagen unit. "
    "Which show is it, and what entry number does the TV catalog assign it?"
)


def test_described_show_is_searched_with_a_short_specific_query(
    registry: ProviderRegistry,
) -> None:
    route = research_route(DESCRIBED)
    assert isinstance(route, EntertainmentRoute)
    assert route.medium == "television" and route.calls
    registry.validate(route.calls[0])
    assert route.calls[0].provider == "wikipedia"
    query = str(route.calls[0].options["query"])
    terms = query.split()
    # A full-text search ANDs its terms: a whole sentence of qualifiers matches
    # nothing, so the query keeps only the more specific few.
    assert 2 <= len(terms) <= 8
    assert len(set(terms)) == len(terms)
    lowered = {term.casefold() for term in terms}
    assert not lowered & {"there", "which", "what", "about", "show", "named"}
    assert terms == sorted(terms, key=query.split().index)


# --------------------------------------------------------------------------- venue

PARK = (
    "Which Major League Baseball club plays at Oracle Park, and what division and "
    "numeric team identifier do the 2024 records give for it?"
)


def test_a_named_ground_is_a_venue_and_not_a_city(registry: ProviderRegistry) -> None:
    route = _route(PARK)
    registry.validate(route.calls[0])
    assert route.venue == "Oracle Park" and route.city is None
    assert route.season == 2024
    # A ground name is not a team name, so it is never sent as a search string.
    assert route.calls[0].options == {"season": 2024}


async def test_the_ground_is_matched_against_the_feed_venue() -> None:
    run = StubRun(
        {
            ("mlb-stats", "teams.search"): [
                record("entity", "mlb:1", "San Diego Padres", division="National League West"),
                record(
                    "entity",
                    "mlb:2",
                    "San Francisco Giants",
                    division="National League West",
                    venue="Oracle Park",
                    season=2024,
                ),
            ]
        },
        question=PARK,
    )
    rows = await collect(run, _route(PARK))
    assert [row.key for row in rows] == ["mlb:2"]
    assert rows[0].fields["division"].value == "National League West"
    assert any("venue" in message for message, _ in run.notes)


# --------------------------------------------------------------------------- club

FRANCHISE = (
    "What numeric team identifier does the National Hockey League's record carry for "
    "the Ottawa Senators, and how is that team's record titled?"
)


def test_a_club_named_after_the_league_is_the_subject(registry: ProviderRegistry) -> None:
    route = _route(FRANCHISE)
    registry.validate(route.calls[0])
    assert route.target == "Ottawa Senators"
    assert route.medium == "nhl"
    assert route.calls[0].options["query"] == "Ottawa Senators"


async def test_a_ground_the_directory_does_not_state_is_reported_not_guessed() -> None:
    question = (
        "Which NHL club plays at Scotiabank Arena, and what numeric team identifier "
        "do the league's records give for it?"
    )
    route = _route(question)
    assert route.venue == "Scotiabank Arena"
    assert "query" not in route.calls[0].options
    run = StubRun(
        {
            ("nhl", "teams.search"): [
                record("entity", "nhl:9", "Ottawa Senators", common_name="Senators"),
                record("entity", "nhl:10", "Toronto Maple Leafs", common_name="Maple Leafs"),
            ]
        },
        question=question,
    )
    rows = await collect(run, route)
    assert rows == []
    limitations = [message for message, incomplete in run.notes if incomplete]
    assert any("no home venue" in message for message in limitations)
