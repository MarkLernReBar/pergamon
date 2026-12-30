"""Sleeper fantasy football: public league scoring rules and weekly matchups."""

from __future__ import annotations

from typing import cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    int_value,
    number_value,
    primitive_id,
    text_value,
)
from pergamon.primitives import Entity, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, unread_note

SLEEPER_HOSTS = ("api.sleeper.app",)
SLEEPER_BASE = "https://api.sleeper.app/v1"
ATTRIBUTION = "Sleeper (docs.sleeper.com); free for non-commercial use"
LIMITS = (
    "Descriptive league data from the public Sleeper API: no projections or forecasts."
)

_LEAGUE_ID_PATTERN = r"^[0-9]{1,32}$"


class LeagueScoringOptions(BaseModel, extra="forbid"):
    league_id: str = Field(
        default="289646328504385536",
        pattern=_LEAGUE_ID_PATTERN,
        description="Numeric Sleeper public league ID.",
    )


class WeeklyMatchupsOptions(BaseModel, extra="forbid"):
    league_id: str = Field(
        default="289646328504385536",
        pattern=_LEAGUE_ID_PATTERN,
        description="Numeric Sleeper public league ID.",
    )
    week: int = Field(ge=1, le=18)


class SleeperAdapter(SourceAdapter):
    provider_id = "sleeper"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Sleeper fantasy football",
            description=(
                "Scoring rules and week-by-week matchups for any public Sleeper league ID. "
                "Sleeper provides no documented projections."
            ),
            homepage="https://docs.sleeper.com",
            license="Sleeper API terms: free for non-commercial use; contact Sleeper to license "
            "commercial use",
            attribution=ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="leagues.scoring_settings",
                    summary="Scoring settings, roster slots and metadata of a Sleeper league.",
                    input_model=LeagueScoringOptions,
                ),
                CapabilityDescriptor(
                    id="leagues.weekly_matchups",
                    summary="Team points, winners, starters and players for one week of a "
                    "Sleeper league.",
                    input_model=WeeklyMatchupsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"leagues.scoring_settings", "leagues.weekly_matchups"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "leagues.scoring_settings":
            return await self._scoring(cast(LeagueScoringOptions, options))
        if capability_id == "leagues.weekly_matchups":
            return await self._matchups(cast(WeeklyMatchupsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _league(self, league_id: str) -> tuple[dict[str, JsonValue], str, int]:
        result = await self._http.get(
            f"{SLEEPER_BASE}/league/{league_id}", allowed_hosts=SLEEPER_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = result.json()
        if body is None:
            raise ResourceNotFound(f"Sleeper has no league {league_id}")
        return as_object(body, context="Sleeper league"), result.url, result.status_code

    @staticmethod
    def _identity(league: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {
            "league_id": text_value(league.get("league_id")),
            "name": text_value(league.get("name")),
            "sport": text_value(league.get("sport")),
            "season": text_value(league.get("season")),
            "season_type": text_value(league.get("season_type")),
            "status": text_value(league.get("status")),
            "total_rosters": int_value(league.get("total_rosters")),
        }

    async def _scoring(self, options: LeagueScoringOptions) -> AdapterResult:
        league, url, status = await self._league(options.league_id)
        scoring = as_object(league.get("scoring_settings"), context="Sleeper scoring_settings")
        rules: dict[str, JsonValue] = {
            key: number
            for key, value in sorted(scoring.items())
            if (number := number_value(value)) is not None
        }
        if not rules:
            raise UpstreamError("Sleeper league has no numeric scoring_settings")
        positions = [
            slot
            for slot in as_list(league.get("roster_positions"), context="Sleeper roster_positions")
            if isinstance(slot, str)
        ]
        identity = self._identity(league)
        record: dict[str, JsonValue] = {
            **identity,
            "kind": "historical_rules" if league.get("status") == "complete" else "league_rules",
            "roster_positions": cast(JsonValue, positions),
            "scoring_settings": rules,
            "nonzero_rules": sum(1 for v in rules.values() if v != 0),
            "limits": LIMITS,
        }
        if isinstance(league.get("metadata"), dict) and league["metadata"]:
            record["metadata"] = league["metadata"]
        if isinstance(league.get("settings"), dict) and league["settings"]:
            record["settings"] = league["settings"]
        title = f"{identity['name']} {identity['season']} scoring settings"
        return AdapterResult(
            data=record,
            source_urls=[url],
            upstream_status=status,
            primitives=[
                Entity(
                    id=primitive_id(self.provider_id, "league", options.league_id),
                    provider=self.provider_id,
                    title=title,
                    url=url,
                    identifiers={"league_id": options.league_id},
                    entity_type="fantasy_league_scoring",
                    name=text_value(league.get("name")) or options.league_id,
                    attributes=record,
                )
            ],
            attribution=ATTRIBUTION,
        )

    async def _matchups(self, options: WeeklyMatchupsOptions) -> AdapterResult:
        league, league_url, _ = await self._league(options.league_id)
        result = await self._http.get(
            f"{SLEEPER_BASE}/league/{options.league_id}/matchups/{options.week}",
            allowed_hosts=SLEEPER_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        rows = as_list(result.json(), context="Sleeper matchups")
        teams: list[dict[str, JsonValue]] = []
        for value in rows:
            row = as_dict(value)
            roster = int_value(row.get("roster_id")) if row else None
            points = number_value(row.get("points")) if row else None
            if row is None or roster is None or points is None:
                continue
            team: dict[str, JsonValue] = {
                "roster_id": roster,
                "matchup_id": int_value(row.get("matchup_id")),
                "points": points,
                "custom_points": number_value(row.get("custom_points")),
            }
            if isinstance(row.get("players"), list):
                team["players"] = row["players"]
            if isinstance(row.get("starters"), list):
                team["starters"] = row["starters"]
            if isinstance(row.get("players_points"), dict):
                team["players_points"] = row["players_points"]
            if isinstance(row.get("starters_points"), list):
                team["starters_points"] = row["starters_points"]
            teams.append(team)
        named = [row for row in map(as_dict, rows) if row and {"roster_id", "points"} <= row.keys()]
        if rows and not named:
            raise UpstreamError("Sleeper sent matchups without a readable roster and points")
        if not teams:
            raise ResourceNotFound(
                f"Sleeper has no matchups for league {options.league_id} week {options.week}"
            )
        by_matchup: dict[int, list[dict[str, JsonValue]]] = {}
        for team in teams:
            matchup = cast(int | None, team["matchup_id"])
            if matchup is not None:
                by_matchup.setdefault(matchup, []).append(team)
        matchups: list[dict[str, JsonValue]] = []
        for matchup, pair in sorted(by_matchup.items()):
            top = max(cast(float, t["points"]) for t in pair)
            leaders = [t for t in pair if t["points"] == top]
            winner = leaders[0]["roster_id"] if len(pair) == 2 and len(leaders) == 1 else None
            matchups.append(
                {"matchup_id": matchup, "teams": cast(JsonValue, pair), "winner_roster_id": winner}
            )
        identity = self._identity(league)
        primitives: list[Primitive] = [
            Observation(
                id=primitive_id(
                    self.provider_id, "matchup", options.league_id, options.week, t["roster_id"]
                ),
                provider=self.provider_id,
                title=f"{identity['name']} {identity['season']} week {options.week}, "
                f"team {t['roster_id']}",
                url=result.url,
                identifiers={"league_id": options.league_id, "roster_id": str(t["roster_id"])},
                metric="sleeper_matchup_points",
                value=t["points"],
                unit="fantasy points",
                dimensions={
                    "league_id": options.league_id,
                    "season": identity["season"],
                    "week": options.week,
                    "roster_id": t["roster_id"],
                    "kind": "actual",
                },
                attributes=dict(t),
            )
            for t in teams
        ]
        return AdapterResult(
            data={
                **identity,
                "week": options.week,
                "kind": "actual",
                "matchups": cast(JsonValue, matchups),
                **unread_note(len(rows) - len(teams), len(rows), context="the Sleeper week"),
                "limits": LIMITS,
            },
            source_urls=[league_url, result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution=ATTRIBUTION,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [SleeperAdapter(http)]
