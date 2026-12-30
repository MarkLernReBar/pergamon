from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.fantasy import (
    LeagueScoringOptions,
    SleeperAdapter,
    WeeklyMatchupsOptions,
    build_adapters,
)

LEAGUE_ID = "289646328504385536"
LEAGUE: dict[str, Any] = {
    "league_id": LEAGUE_ID,
    "name": "Sleeper Friends League",
    "sport": "nfl",
    "season": "2018",
    "season_type": "regular",
    "status": "complete",
    "total_rosters": 12,
    "roster_positions": ["QB", "RB", "RB", "WR", "WR", "TE", "FLEX", "DEF", "BN"],
    "scoring_settings": {"rec": 1.0, "pass_int": -2.0, "rush_td": 6.0, "sack": 1.0, "label": "x"},
    "last_author_display_name": "SomeManager",
    "metadata": {"trophy_winner": "x"},
}
MATCHUPS: list[dict[str, Any]] = [
    {
        "roster_id": 1,
        "matchup_id": 2,
        "points": 148.04,
        "custom_points": None,
        "players": ["1352"],
        "starters": ["421"],
        "players_points": {"1352": 9.1},
    },
    {"roster_id": 2, "matchup_id": 2, "points": 120.5, "custom_points": None, "players": []},
    {"roster_id": 3, "matchup_id": 1, "points": 99.0, "custom_points": 99.0},
    {"roster_id": 4, "matchup_id": 1, "points": 99.0, "custom_points": None},
]


def adapter(
    settings: Any,
    requests: list[httpx.Request],
    league: Any = LEAGUE,
    matchups: Any = MATCHUPS,
    status: int = 200,
) -> SleeperAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "x"})
        if request.url.path == f"/v1/league/{LEAGUE_ID}":
            return httpx.Response(200, content=json.dumps(league))
        if request.url.path.startswith(f"/v1/league/{LEAGUE_ID}/matchups/"):
            return httpx.Response(200, json=matchups)
        return httpx.Response(404)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    built = build_adapters(http)[0]
    assert isinstance(built, SleeperAdapter)
    return built


@pytest.mark.asyncio
async def test_scoring_settings_returns_rules_and_metadata(settings) -> None:
    requests: list[httpx.Request] = []
    result = await call_adapter(adapter(settings, requests), "leagues.scoring_settings", {})
    assert [str(r.url) for r in requests] == [f"https://api.sleeper.app/v1/league/{LEAGUE_ID}"]
    data: Any = result.data
    assert data["kind"] == "historical_rules" and data["season"] == "2018"
    assert data["scoring_settings"] == {"pass_int": -2.0, "rec": 1.0, "rush_td": 6.0, "sack": 1.0}
    assert data["nonzero_rules"] == 4 and "no projections" in data["limits"]
    assert data["metadata"] == {"trophy_winner": "x"}
    assert result.source_urls == [f"https://api.sleeper.app/v1/league/{LEAGUE_ID}"]
    assert result.primitives[0].url == result.source_urls[0]


@pytest.mark.asyncio
async def test_weekly_matchups_pair_teams_and_keep_players(settings) -> None:
    requests: list[httpx.Request] = []
    result = await call_adapter(adapter(settings, requests), "leagues.weekly_matchups", {"week": 1})
    assert [r.url.path for r in requests] == [
        f"/v1/league/{LEAGUE_ID}",
        f"/v1/league/{LEAGUE_ID}/matchups/1",
    ]
    data: Any = result.data
    assert data["kind"] == "actual" and data["week"] == 1 and data["season"] == "2018"
    assert all(r.url == result.source_urls[-1] for r in result.primitives)
    assert [(m["matchup_id"], m["winner_roster_id"]) for m in data["matchups"]] == [
        (1, None),
        (2, 1),
    ]
    assert data["matchups"][1]["teams"][0] == {
        "roster_id": 1,
        "matchup_id": 2,
        "points": 148.04,
        "custom_points": None,
        "players": ["1352"],
        "starters": ["421"],
        "players_points": {"1352": 9.1},
    }
    assert len(result.primitives) == 4
    assert result.primitives[0].dimensions["kind"] == "actual"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_empty_week_is_not_found(settings) -> None:
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            adapter(settings, [], matchups=[]), "leagues.weekly_matchups", {"week": 18}
        )


@pytest.mark.asyncio
async def test_active_in_season_league_is_allowed(settings) -> None:
    live = {**LEAGUE, "status": "in_season"}
    result = await call_adapter(
        adapter(settings, [], league=live), "leagues.weekly_matchups", {"week": 1}
    )
    assert result.data["status"] == "in_season"
    assert len(result.data["matchups"]) == 2


@pytest.mark.asyncio
async def test_missing_league_and_upstream_error(settings) -> None:
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter(settings, [], league=None), "leagues.scoring_settings", {})
    with pytest.raises(UpstreamError):
        await call_adapter(adapter(settings, [], status=503), "leagues.scoring_settings", {})


def test_any_numeric_league_id_and_bounded_weeks() -> None:
    assert LeagueScoringOptions.model_validate({"league_id": "198946952535085056"})
    assert LeagueScoringOptions.model_validate({"league_id": "123456789012345678"})
    with pytest.raises(ValidationError):
        LeagueScoringOptions.model_validate({"league_id": "not-numeric"})
    with pytest.raises(ValidationError):
        WeeklyMatchupsOptions.model_validate({"week": 19})
    with pytest.raises(ValidationError):
        WeeklyMatchupsOptions.model_validate({"week": 1, "user": "x"})


async def test_changed_matchups_raise_and_no_matchups_are_not_found(settings) -> None:
    options = {"league_id": LEAGUE_ID, "week": 3}
    with pytest.raises(UpstreamError, match="readable roster"):
        changed = adapter(settings, [], matchups=[{"team": 1, "score": 9.0}])
        await call_adapter(changed, "leagues.weekly_matchups", options)
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter(settings, [], matchups=[]), "leagues.weekly_matchups", options)
