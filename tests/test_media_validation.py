"""Wordings that carry no plot verb, a determiner before the club, or a count first.

The works and clubs are invented. What is checked is the reading rule, not an
answer: a run described by its seasons and setting, a division asked for as
"the division the <club> ...", and a sentence that opens with a number word.
No case reaches the network.
"""

from __future__ import annotations

import pytest
from test_media_qualifiers import StubRun, record

from pergamon.intents.entertainment import (
    EntertainmentRoute,
    _query_terms,
    collect,
    research_route,
)


def _route(question: str) -> EntertainmentRoute:
    route = research_route(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


@pytest.mark.parametrize(
    "question",
    [
        "Name the Lisbon-set BBC comedy of the 1990s that spent four seasons on the "
        "ferry crews, the tram depot and the harbour office, and list its genre labels.",
        "Which invented network drama spent three seasons covering the salt trade, the "
        "customs house and the lighthouse service? Give its genre labels.",
    ],
)
def test_a_series_described_by_its_seasons_and_setting_is_looked_up_by_description(
    question: str,
) -> None:
    route = _route(question)
    assert route.medium == "television" and route.target is None
    assert route.calls[0].provider == "wikipedia"
    terms = _query_terms(question)
    assert not {"spent", "four", "three"} & set(terms)


def test_a_description_with_no_television_cue_is_still_not_a_series() -> None:
    route = research_route("Name the Lisbon-set bakery that spent four weeks on the tram depot.")
    assert not (isinstance(route, EntertainmentRoute) and route.medium == "television")


@pytest.mark.parametrize(
    "question",
    [
        "Give the division the Tacoma Herons competed in during the 2023 season and the "
        "numeric team id they are listed under.",
        "Which league did the Tacoma Herons play in during 2023, and under what numeric team id?",
    ],
)
def test_a_club_after_a_division_noun_is_the_team_asked_about(question: str) -> None:
    route = _route(question)
    assert route.target == "Tacoma Herons"
    assert route.season == 2023
    assert [call.provider for call in route.calls] == ["mlb-stats", "nhl"]


FIXTURE = (
    "One fixture on the Friday that opened matchday 5 of the 2023-24 German Bundesliga "
    "kicked off at 18:30 UTC. Which two clubs played, and what kickoff timestamp is recorded?"
)


def test_a_leading_count_is_not_read_as_a_club() -> None:
    route = _route(FIXTURE)
    assert route.target is None and route.subject is None
    assert route.matchday == 5 and route.season == 2023
    assert route.weekday == 4 and route.kickoff == "18:30"


async def test_the_weekday_and_kickoff_choose_the_one_fixture_when_no_club_is_named() -> None:
    def match(identifier: int, home: str, away: str, stamp: str):
        return record(
            "event",
            f"openliga:match/{identifier}",
            f"{home} vs {away}",
            match_id=identifier,
            home_team=home,
            away_team=away,
            matchday=5,
            kickoff_utc=stamp,
        )

    pages = {
        ("openliga", "matches.matchday", "", "bl1", "5"): [
            match(1, "SC Hafenstadt", "FC Nordtal", "2023-09-22T18:30:00Z"),
            match(2, "TSV Ostheim", "VfL Westfeld", "2023-09-23T13:30:00Z"),
            match(3, "FC Silberbach", "SV Talheim", "2023-09-23T18:30:00Z"),
        ]
    }
    route = _route(FIXTURE)
    rows = await collect(StubRun(pages, question=FIXTURE), route)
    assert [row.key for row in rows] == ["openliga:match/1"]
