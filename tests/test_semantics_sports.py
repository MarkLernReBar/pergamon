"""Club identification by city and division, and wording that must not read as a player question.

Every club, city and division here is made up so the shared language rules are what
is under test. A division narrows clubs that share a city; it is never a club, and
clubs that still share a city stay candidates.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents.entertainment import EntertainmentRoute, collect, interpret
from pergamon.research import Record, RecordCall
from pergamon.run import Pick

CITY_QUESTION = (
    "Which Major League Baseball club based in Harbor City plays in the {division}, "
    "and what is its MLB Stats API team ID?"
)


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="entity", title=title, facts=facts)


class StubRun:
    def __init__(self, rows: list[Record]) -> None:
        self.rows = rows
        self.request = SimpleNamespace(limit=10, question="")
        self.report = SimpleNamespace(sources=[])
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return [Pick(0, row) for row in self.rows][:size]


def _route(question: str) -> EntertainmentRoute:
    route = interpret(question)
    assert isinstance(route, EntertainmentRoute), question
    return route


LANTERNS = record(
    "mlb-stats:team/1",
    "Harbor City Lanterns",
    location="Harbor City",
    division="National League West",
)
GULLS = record(
    "mlb-stats:team/2", "Harbor City Gulls", location="Harbor City", division="American League West"
)


@pytest.mark.parametrize("division", ["National League West", "NL West"])
def test_a_division_is_a_constraint_not_a_club(division: str) -> None:
    route = _route(CITY_QUESTION.format(division=division))
    assert route.medium == "mlb"
    assert route.target is None
    assert route.city == "Harbor City"
    assert route.division == "national league west"
    assert [item.options for item in route.calls] == [{"query": "Harbor City"}]


async def test_the_division_chooses_between_clubs_sharing_a_city() -> None:
    route = _route(CITY_QUESTION.format(division="National League West"))
    rows = await collect(StubRun([GULLS, LANTERNS]), route)  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["mlb-stats:team/1"]


async def test_a_division_no_club_in_the_city_plays_in_cites_nothing() -> None:
    route = _route(CITY_QUESTION.format(division="National League Central"))
    run = StubRun([GULLS, LANTERNS])
    assert await collect(run, route) == []  # type: ignore[arg-type]
    assert run.notes


async def test_clubs_sharing_a_city_stay_candidates_without_a_division() -> None:
    question = "Which MLB club is based in Harbor City, and what is its MLB Stats API team ID?"
    route = _route(question)
    assert route.division is None
    rows = await collect(StubRun([GULLS, LANTERNS]), route)  # type: ignore[arg-type]
    assert sorted(row.key for row in rows) == ["mlb-stats:team/1", "mlb-stats:team/2"]


def test_a_possessive_city_beside_the_league_name_names_the_club_city() -> None:
    route = _route(
        "In which division does Harbor City's Major League Baseball club play, "
        "and what is its MLB Stats API team ID?"
    )
    assert route.target == "Harbor City"
    assert route.calls[0].options == {"query": "Harbor City"}


async def test_the_possessive_city_reads_the_division_from_the_record() -> None:
    route = _route(
        "In which division does Harbor City's Major League Baseball club play, "
        "and what is its MLB Stats API team ID?"
    )
    rows = await collect(StubRun([LANTERNS]), route)  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["mlb-stats:team/1"]
    assert rows[0].fields["division"].value == "National League West"


def test_a_person_who_plays_is_still_not_a_club() -> None:
    assert (
        interpret(
            "Which position does Harbor City's captain play, and what is the MLB Stats API team ID?"
        )
        is None
    )


async def test_one_hockey_city_with_two_franchises_keeps_both_candidates() -> None:
    route = _route(
        "What is the NHL Stats API team ID of the National Hockey League franchise in Harbor City?"
    )
    assert route.medium == "nhl"
    assert route.city == "Harbor City"
    rows = await collect(
        StubRun(
            [
                record("nhl:team/1", "Harbor City Old Gulls", franchise_id=9),
                record("nhl:team/2", "Harbor City Lanterns", franchise_id=17),
            ]
        ),  # type: ignore[arg-type]
        route,
    )
    assert len(rows) == 2
