"""Prove the supplemental auditor checks exact fields and fails honestly."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from acceptance.adjudicate import MISSES, Audit, audit_directory  # noqa: E402

QUESTIONS = [
    {
        "id": "places-04",
        "domain": "places",
        "question": "ZIP 15213 city and temperature?",
        "expect": [
            {
                "host": "api.zippopotam.us",
                "checks": [
                    {"path": "facts.name", "op": "eq", "value": "Pittsburgh"},
                    {"path": "identifiers.state_code", "op": "eq", "value": "PA"},
                ],
            },
            {
                "host": "api.open-meteo.com",
                "checks": [
                    {
                        "path": "facts.value.temperature_2m",
                        "op": "near",
                        "value": 5.3,
                        "tolerance": 0.5,
                    }
                ],
            },
        ],
    },
    {
        "id": "places-05",
        "domain": "places",
        "question": "ZIP 98101 city and temperature?",
        "expect": [
            {
                "host": "api.zippopotam.us",
                "checks": [
                    {"path": "facts.name", "op": "eq", "value": "Seattle"},
                    {"path": "identifiers.state_code", "op": "eq", "value": "WA"},
                ],
            },
            {
                "host": "api.open-meteo.com",
                "checks": [
                    {
                        "path": "facts.value.temperature_2m",
                        "op": "near",
                        "value": 1.9,
                        "tolerance": 0.5,
                    }
                ],
            },
        ],
    },
    {
        "id": "banking-09",
        "domain": "banking",
        "question": "RSSD for Simmons Bank?",
        "expect": [
            {
                "host": "api.fdic.gov",
                "checks": [
                    {
                        "path": "identifiers.fdic_rssd_id",
                        "op": "eq",
                        "value": "1094828",
                    },
                    {"path": "title", "op": "contains", "value": "Simmons Bank"},
                ],
            }
        ],
    },
    {
        "id": "economics-09",
        "domain": "economics",
        "question": "Japan population 2020?",
        "expect": [
            {
                "host": "api.worldbank.org",
                "checks": [
                    {"path": "id", "op": "eq", "value": "worldbank:indicator:JP:2020"},
                    {"path": "facts.value", "op": "eq", "value": 126261000},
                    {"path": "dimensions.country", "op": "eq", "value": "JP"},
                    {"path": "facts.observed_at", "op": "contains", "value": "2020-01-01"},
                ],
            }
        ],
    },
]


def today_slot(timezone: str, hour: int, minute: int) -> str:
    day = datetime.now(ZoneInfo(timezone)).date()
    return f"{day.isoformat()}T{hour:02d}:{minute:02d}"


def retrieval(slot: str, timezone: str) -> str:
    observed = datetime.fromisoformat(slot).replace(tzinfo=ZoneInfo(timezone))
    return (observed.astimezone(UTC) + timedelta(minutes=4)).isoformat()


class Weather:
    def __init__(
        self,
        request_lat: float,
        grid: tuple[float, float],
        timezone: str,
        slot: str,
        report_value: float,
        provider_value: float | None = None,
        current_slot: str | None = None,
        history: tuple[list[str], list[float]] | None = None,
        archive: tuple[list[str], list[float]] | None = None,
        current_grid: tuple[float, float] | None = None,
    ) -> None:
        self.request_lat = request_lat
        self.grid = grid
        self.timezone = timezone
        self.slot = slot
        self.report_value = report_value
        self.provider_value = report_value if provider_value is None else provider_value
        self.current_slot = current_slot
        self.history = history
        self.archive = archive
        self.current_grid = current_grid


PLACES = {
    "15213": {
        "city": "Pittsburgh",
        "state": "PA",
        "latitude": "40.444",
        "longitude": "-79.9552",
        "request_lat": 40.444,
        "request_lon": -79.9552,
        "grid": (40.44001, -79.970955),
        "timezone": "America/New_York",
    },
    "98101": {
        "city": "Seattle",
        "state": "WA",
        "latitude": "47.6114",
        "longitude": "-122.3305",
        "request_lat": 47.6114,
        "request_lon": -122.3305,
        "grid": (47.621212, -122.33495),
        "timezone": "America/Los_Angeles",
    },
}


def weathers(
    pgh: Weather | None = None, sea: Weather | None = None
) -> dict[float, Weather]:
    if pgh is None:
        pgh = Weather(
            40.444,
            PLACES["15213"]["grid"],
            "America/New_York",
            today_slot("America/New_York", 13, 45),
            7.8,
        )
    if sea is None:
        sea = Weather(
            47.6114,
            PLACES["98101"]["grid"],
            "America/Los_Angeles",
            today_slot("America/Los_Angeles", 10, 45),
            4.5,
        )
    return {40.444: pgh, 47.6114: sea}


def field(value: Any, source: int, path: str, record_id: str) -> dict[str, Any]:
    return {"value": value, "source": source, "record_id": record_id, "path": path}


def place_report(code: str, weather: Weather) -> dict[str, Any]:
    place = PLACES[code]
    postal_id = f"zippopotam:US:{code}"
    weather_id = f"openmeteo:{weather.grid[0]}:{weather.grid[1]}:{weather.slot}"
    fetched = retrieval(weather.slot, weather.timezone)
    return {
        "status": "complete",
        "sources": [
            {
                "call": {
                    "provider": "zippopotam",
                    "capability": "postal.lookup",
                    "options": {"country": "US", "postal_code": code},
                },
                "status": "ok",
                "provenance": {
                    "source_urls": [f"https://api.zippopotam.us/us/{code}"],
                    "fetched_at": fetched,
                },
            },
            {
                "call": {
                    "provider": "openmeteo",
                    "capability": "forecast.get",
                    "options": {
                        "latitude": place["request_lat"],
                        "longitude": place["request_lon"],
                        "temperature_unit": "celsius",
                    },
                },
                "status": "ok",
                "provenance": {
                    "source_urls": ["https://api.open-meteo.com/v1/forecast"],
                    "fetched_at": fetched,
                },
            },
        ],
        "rows": [
            {
                "key": postal_id,
                "fields": {
                    "name": field(place["city"], 0, "facts.name", postal_id),
                    "identifiers": field(
                        {"state_code": place["state"], "postal_code": code},
                        0,
                        "identifiers",
                        postal_id,
                    ),
                    "latitude": field(place["latitude"], 0, "facts.latitude", postal_id),
                    "longitude": field(place["longitude"], 0, "facts.longitude", postal_id),
                },
            },
            {
                "key": weather_id,
                "fields": {
                    "value": field(
                        {
                            "time": weather.slot,
                            "interval": 900,
                            "temperature_2m": weather.report_value,
                        },
                        1,
                        "facts.value",
                        weather_id,
                    ),
                    "unit": field("°C", 1, "facts.unit", weather_id),
                    "observed_at": field(
                        weather.slot + ":00", 1, "facts.observed_at", weather_id
                    ),
                    "dimensions": field(
                        {
                            "latitude": weather.grid[0],
                            "longitude": weather.grid[1],
                            "timezone": weather.timezone,
                            "units": {
                                "time": "iso8601",
                                "interval": "seconds",
                                "temperature_2m": "°C",
                            },
                        },
                        1,
                        "facts.dimensions",
                        weather_id,
                    ),
                },
            },
        ],
    }


def bank_report() -> dict[str, Any]:
    record_id = "fdic-banks:3890"
    source = {
        "status": "ok",
        "provenance": {
            "source_urls": ["https://api.fdic.gov/banks/institutions"],
            "fetched_at": "2026-12-12T18:50:04Z",
        },
    }
    return {
        "status": "complete",
        "sources": [
            {
                **source,
                "call": {
                    "provider": "fdic-banks",
                    "capability": "institutions.search",
                    "options": {"name": "Simmons Bank", "state": "AR"},
                },
            },
            {
                **source,
                "call": {
                    "provider": "fdic-banks",
                    "capability": "institutions.get",
                    "options": {"cert": 3890},
                },
            },
        ],
        "rows": [
            {
                "key": record_id,
                "fields": {
                    "name": field("Simmons Bank", 1, "title", record_id),
                    "certificate_number": field(
                        "3890", 1, "identifiers.fdic_cert", record_id
                    ),
                    "federal_reserve_rssd_id": field(
                        "663245", 1, "identifiers.fdic_rssd_id", record_id
                    ),
                    "holding_company_rssd_id": field(
                        "1094828", 1, "identifiers.fdic_holding_company_rssd_id", record_id
                    ),
                    "headquarters": field(
                        "Pine Bluff, AR", 1, "facts.headquarters", record_id
                    ),
                },
            }
        ],
    }


def economics_report() -> dict[str, Any]:
    record_id = "worldbank:SP.POP.TOTL:JP:2020"
    return {
        "status": "complete",
        "sources": [
            {
                "call": {
                    "provider": "worldbank",
                    "capability": "indicators.series",
                    "options": {"country": "JP", "indicator": "SP.POP.TOTL", "year": 2020},
                },
                "status": "ok",
                "provenance": {
                    "source_urls": ["https://api.worldbank.org/v2/country/JP/indicator/SP.POP.TOTL"],
                    "fetched_at": "2026-12-12T18:50:07Z",
                },
            }
        ],
        "rows": [
            {
                "key": record_id,
                "fields": {
                    "id": field(record_id, 0, "id", record_id),
                    "identifiers": field(
                        {"indicator": "SP.POP.TOTL"}, 0, "identifiers", record_id
                    ),
                    "value": field(126261000, 0, "facts.value", record_id),
                    "observed_at": field(
                        "2020-01-01T00:00:00Z", 0, "facts.observed_at", record_id
                    ),
                    "dimensions": field(
                        {"country": "JP", "indicator": "SP.POP.TOTL"},
                        0,
                        "facts.dimensions",
                        record_id,
                    ),
                },
            }
        ],
    }


def all_reports(weather: dict[float, Weather]) -> dict[str, dict[str, Any]]:
    return {
        "places-04": place_report("15213", weather[40.444]),
        "places-05": place_report("98101", weather[47.6114]),
        "banking-09": bank_report(),
        "economics-09": economics_report(),
    }


def om_current(weather: Weather) -> dict[str, Any]:
    grid = weather.current_grid or weather.grid
    return {
        "latitude": grid[0],
        "longitude": grid[1],
        "timezone": weather.timezone,
        "current": {
            "time": weather.current_slot or weather.slot,
            "interval": 900,
            "temperature_2m": weather.provider_value,
        },
        "current_units": {
            "time": "iso8601",
            "interval": "seconds",
            "temperature_2m": "°C",
        },
    }


def om_series(weather: Weather, times: list[str], values: list[float]) -> dict[str, Any]:
    return {
        "latitude": weather.grid[0],
        "longitude": weather.grid[1],
        "timezone": weather.timezone,
        "minutely_15": {"time": times, "temperature_2m": values},
        "minutely_15_units": {"time": "iso8601", "temperature_2m": "°C"},
    }


class Publishers:
    def __init__(self, weather: dict[float, Weather]) -> None:
        self.weather = weather
        self.requests: list[httpx.Request] = []
        self.fdic: dict[str, Any] = {
            "CERT": 3890,
            "NAME": "Simmons Bank",
            "CITY": "Pine Bluff",
            "STALP": "AR",
            "FED_RSSD": "663245",
            "RSSDHCR": "1094828",
            "ACTIVE": 1,
        }
        self.worldbank_value = 126261000

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        if host == "api.zippopotam.us":
            code = request.url.path.rsplit("/", 1)[-1]
            place = PLACES[code]
            return httpx.Response(
                200,
                json={
                    "places": [
                        {
                            "postal code": code,
                            "place name": place["city"],
                            "state abbreviation": place["state"],
                            "latitude": place["latitude"],
                            "longitude": place["longitude"],
                        }
                    ]
                },
            )
        if host in ("api.open-meteo.com", "historical-forecast-api.open-meteo.com"):
            weather = self.weather[float(request.url.params["latitude"])]
            if request.url.params.get("current"):
                return httpx.Response(200, json=om_current(weather))
            series = (
                weather.history
                if host == "api.open-meteo.com"
                else weather.archive
            )
            times, values = (
                series
                if series is not None
                else ([weather.slot], [weather.provider_value])
            )
            return httpx.Response(200, json=om_series(weather, times, values))
        if host == "api.fdic.gov":
            return httpx.Response(200, json={"meta": {}, "data": [{"data": self.fdic}]})
        if host == "api.worldbank.org":
            return httpx.Response(
                200,
                json=[
                    {"page": 1},
                    [
                        {
                            "indicator": {"id": "SP.POP.TOTL", "value": "Population, total"},
                            "country": {"id": "JP", "value": "Japan"},
                            "date": "2020",
                            "value": self.worldbank_value,
                        }
                    ],
                ],
            )
        raise AssertionError(f"unexpected publisher {host}")


def run(
    tmp_path: Path,
    publishers: Publishers,
    reports: dict[str, dict[str, Any]],
) -> Audit:
    raw = tmp_path / "raw"
    raw.mkdir()
    for case_id, payload in reports.items():
        (raw / f"{case_id}.json").write_text(json.dumps(payload))
    questions = tmp_path / "questions.json"
    questions.write_text(json.dumps(QUESTIONS))
    with httpx.Client(
        transport=httpx.MockTransport(publishers), follow_redirects=False
    ) as client:
        audit = audit_directory(raw, questions, client)
    assert [case.id for case in audit.cases] == list(MISSES)
    return audit


def case(audit: Audit, case_id: str):
    return next(case for case in audit.cases if case.id == case_id)


def test_four_misses_are_independently_corroborated(tmp_path: Path) -> None:
    publishers = Publishers(weathers())
    audit = run(tmp_path, publishers, all_reports(publishers.weather))

    assert audit.exit_code == 0
    assert [case.status for case in audit.cases] == ["confirmed"] * 4
    assert len(publishers.requests) == 6
    assert all(
        reference.startswith("https://") for case in audit.cases for reference in case.references
    )

    pittsburgh = case(audit, "places-04")
    assert pittsburgh.suite is not None
    assert pittsburgh.suite["provider_value_at_slot"] == 7.8
    assert pittsburgh.suite["target_reproduced_at_slot"] is False

    bank = case(audit, "banking-09")
    assert bank.suite is not None
    assert bank.suite["suite_value_reads"] == "RSSDHCR"
    assert bank.suite["provider_FED_RSSD"] == "663245"

    economics = case(audit, "economics-09")
    assert economics.suite is not None
    assert economics.suite["series_id_in_suite_id"] is False

    dump = json.dumps(audit.model_dump(mode="json"))
    assert str(tmp_path) not in dump


def test_exact_slot_is_required_and_never_substituted(tmp_path: Path) -> None:
    weather = weathers()
    pgh = weather[40.444]
    pgh.current_slot = pgh.slot[:11] + "13:30"
    pgh.history = ([pgh.current_slot, pgh.slot[:11] + "14:00"], [7.8, 7.9])
    pgh.archive = pgh.history
    publishers = Publishers(weather)
    audit = run(tmp_path, publishers, all_reports(weather))

    pittsburgh = case(audit, "places-04")
    assert pittsburgh.status == "failed"
    assert pgh.slot in pittsburgh.why
    assert "no other slot was substituted" in pittsburgh.why
    assert audit.exit_code == 1


def test_diverges_when_publisher_value_differs_at_slot(tmp_path: Path) -> None:
    weather = weathers()
    pgh = weather[40.444]
    pgh.provider_value = 9.9
    publishers = Publishers(weather)
    audit = run(tmp_path, publishers, all_reports(weather))

    pittsburgh = case(audit, "places-04")
    assert pittsburgh.status == "diverged"
    assert "9.9" in pittsburgh.why
    assert audit.exit_code == 1


def test_archive_corroboration_is_reported_as_a_revision(tmp_path: Path) -> None:
    weather = weathers()
    pgh = weather[40.444]
    pgh.provider_value = 9.9
    pgh.history = ([pgh.slot[:11] + "13:30"], [9.9])
    pgh.archive = ([pgh.slot], [7.8])
    publishers = Publishers(weather)
    audit = run(tmp_path, publishers, all_reports(weather))

    pittsburgh = case(audit, "places-04")
    assert pittsburgh.status == "confirmed-with-revision"
    assert "fresh-current" in pittsburgh.why
    assert audit.exit_code == 0


def test_grid_change_fails_with_a_specific_reason(tmp_path: Path) -> None:
    weather = weathers()
    weather[40.444].current_grid = (41.0, -80.0)
    publishers = Publishers(weather)
    audit = run(tmp_path, publishers, all_reports(weather))

    pittsburgh = case(audit, "places-04")
    assert pittsburgh.status == "failed"
    assert "grid" in pittsburgh.why
    assert audit.exit_code == 1


def test_missing_raw_response_fails(tmp_path: Path) -> None:
    publishers = Publishers(weathers())
    reports = all_reports(publishers.weather)
    del reports["places-05"]
    audit = run(tmp_path, publishers, reports)

    seattle = case(audit, "places-05")
    assert seattle.status == "failed"
    assert "absent" in seattle.why
    assert audit.exit_code == 1


def test_worldbank_value_change_diverges(tmp_path: Path) -> None:
    publishers = Publishers(weathers())
    publishers.worldbank_value = 125000000
    audit = run(tmp_path, publishers, all_reports(publishers.weather))

    economics = case(audit, "economics-09")
    assert economics.status == "diverged"
    assert "125,000,000" in economics.why
    assert audit.exit_code == 1


def test_a_correct_weather_reading_for_a_different_location_fails(tmp_path: Path) -> None:
    weather = weathers()
    reports = all_reports(weather)
    reports["places-04"]["sources"][1]["call"]["options"]["longitude"] = 0.0
    audit = run(tmp_path, Publishers(weather), reports)
    result = case(audit, "places-04")
    assert audit.exit_code == 1 and result.status == "diverged"
    assert "weather.location-from-postal-record" in [c.name for c in result.checks if not c.ok]
