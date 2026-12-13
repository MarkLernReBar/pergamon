"""Routing for rephrased team-directory and described-act questions.

Subjects are synthetic: the module routes on sentence shape, never on a name.
"""

from __future__ import annotations

import pytest

from pergamon.intents.entertainment import EntertainmentRoute, interpret, research_route


def _team_route(question: str) -> EntertainmentRoute:
    route = interpret(question)
    assert isinstance(route, EntertainmentRoute)
    return route


@pytest.mark.parametrize(
    "question",
    [
        "Which division housed the Harbor Lanterns in the 2019 season, and which numeric "
        "team id does the league's team feed assign to them?",
        "Harbor Lanterns, 2019 season: which division did they compete in, and what numeric "
        "team id are they listed under?",
    ],
)
def test_club_named_without_a_did_for_frame_still_reaches_the_team_directories(
    question: str,
) -> None:
    route = _team_route(question)
    assert route.target == "Harbor Lanterns"
    assert route.season == 2019
    assert [(c.provider, c.capability) for c in route.calls] == [
        ("mlb-stats", "teams.search"),
        ("nhl", "teams.search"),
    ]
    assert route.calls[0].options == {"query": "Harbor Lanterns", "season": 2019}


def test_a_leading_phrase_is_not_a_club_without_a_feed_cue() -> None:
    assert interpret("Harbor Lanterns, 2019 season: how did the year go?") is None


def test_a_leading_league_name_is_not_the_club() -> None:
    route = interpret("MLB, 2019 season: what numeric team id is assigned to the Ridge Foxes?")
    assert isinstance(route, EntertainmentRoute)
    assert route.target == "Ridge Foxes"


def test_retirement_announcement_after_a_long_gloss_describes_a_music_act() -> None:
    route = research_route(
        "Which Nordic synth-pop duo, known for performing in mirrored masks, announced in "
        "2018 that it was retiring? Identify its artist entry and the tags describing its style."
    )
    assert isinstance(route, EntertainmentRoute)
    assert route.medium == "music"
    assert route.clarify is None
    (call,) = route.calls
    assert call.provider == "wikipedia"
    query = str(call.options["query"]).split()
    assert {"nordic", "masks"} <= set(query)
    assert not {"identify", "entry", "artist"} & set(query)


def test_a_title_first_release_year_is_carried_into_the_search() -> None:
    route = research_route(
        "Glass Meridian came out in 1984 from an Irish folk band that formed in Cork in 1971. "
        "Which band is it, and what style tags appear on its artist entry?"
    )
    assert isinstance(route, EntertainmentRoute)
    assert route.release == ("Glass Meridian", "1984")
    assert route.calls[0].options["query"] == "band Glass Meridian 1984"


def test_a_sentence_that_only_opens_with_a_capital_is_not_a_release() -> None:
    route = research_route(
        "Which Irish folk band that formed in Cork in 1971 came out in 1984 with a new sound?"
    )
    assert isinstance(route, EntertainmentRoute)
    assert route.release is None
