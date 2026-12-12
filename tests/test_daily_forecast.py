"""A forecast must answer the requested local date, never today's current observation."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.errors import PrimitiveMappingError
from pergamon.forecast import _dates
from pergamon.mappers_opendata import openmeteo_forecast


@pytest.mark.parametrize(
    ("question", "name"),
    [
        ("Will it rain in Dublin, Ireland tomorrow?", "Dublin, Ireland"),
        (
            "Which temperatures should I expect in Lisbon, Portugal this weekend?",
            "Lisbon, Portugal",
        ),
        ("What's the forecast for Nairobi, Kenya for the next three days?", "Nairobi, Kenya"),
        ("Weather in Cambridge, MA next Monday", "Cambridge, Massachusetts"),
    ],
)
def test_weather_query_keeps_the_place_separate_from_the_time(settings, question, name):
    settings.enable_ask = True
    with TestClient(create_app(settings)) as client:
        result = client.post("/v1/ask", json={"question": question, "preview": True}).json()
    assert result["status"] == "preview"
    assert result["calls"][0]["options"]["name"] == name
    assert "Daily forecast" in result["coverage"]["scope"]


@pytest.mark.parametrize(
    "question",
    [
        "What was the weather in London last week?",
        "Weather in Málaga, Spain yesterday?",
        "Weather in Paris for 19 days",
        "Will it rain in Dublin tomorrow morning?",
        "What's the weather forecast in Berlin for Friday and Saturday?",
        "What is the weather at latitude 41.8, longitude -87.6 on 2020-01-01?",
    ],
)
def test_do_not_return_current_conditions_for_an_unsupported_time(settings, question):
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(pytest.fail), resolve_dns=False)
    ) as client:
        result = client.post("/v1/ask", json={"question": question}).raise_for_status().json()
    assert result["status"] in {"clarify", "unsupported"}
    assert not result["calls"] and not result["sources"]


def test_weekdays_and_weekends_cross_year():
    monday = date(2025, 12, 29)
    assert _dates(monday, "monday") == [monday]
    assert _dates(monday, "next monday") == [date(2026, 1, 5)]
    assert _dates(monday, "this weekend") == [date(2026, 1, 3), date(2026, 1, 4)]
    sunday = date(2026, 1, 4)
    assert _dates(sunday, "this weekend") == [sunday]
    assert _dates(sunday, "next weekend") == [date(2026, 1, 10), date(2026, 1, 11)]


@pytest.mark.parametrize("mode", ["correct", "stale", "missing", "truncated"])
def test_date_and_units_stay_attached_to_grid_record(settings, mode):
    settings.enable_ask = True
    zone = "Pacific/Auckland"
    today = datetime.now(UTC).astimezone(ZoneInfo(zone)).date()
    start = today if mode != "stale" else today - timedelta(days=1)

    def publisher(req):
        args = req.url.params
        assert req.url.host == "api.open-meteo.com"
        assert args["timezone"] == "auto"
        assert "current" not in args and args["temperature_unit"] == "fahrenheit"
        assert args["forecast_days"] == "2"
        measurements = args["daily"].split(",")
        daily = {k: [41, 42] for k in measurements}
        if mode == "missing":
            daily["rain_sum"][1] = None
        if mode == "truncated":
            daily["rain_sum"].pop()
        daily["time"] = [str(start), str(start + timedelta(days=1))]
        units = dict.fromkeys(measurements, "mm")
        units.update(
            temperature_2m_max="°F",
            temperature_2m_min="°F",
            precipitation_probability_max="%",
            wind_speed_10m_max="km/h",
            snowfall_sum="cm",
        )
        return httpx.Response(
            200,
            json={
                "timezone": zone,
                "latitude": -36.86,
                "longitude": 174.76,
                "daily": daily,
                "daily_units": units,
            },
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:
        doc = (
            client.post(
                "/v1/ask",
                json={
                    "question": "Forecast in Fahrenheit at -36.85, 174.76 tomorrow?"
                },
            )
            .raise_for_status()
            .json()
        )
    if mode in ("stale", "truncated"):
        assert not doc["rows"] and doc["status"] in ("empty", "failed")
        return
    assert doc["status"] == ("partial" if mode == "missing" else "complete")
    (row,) = doc["rows"]
    fields = row["fields"]
    assert fields["value"]["value"]["time"] == str(today + timedelta(days=1))
    assert fields["value"]["value"]["temperature_2m_max"] == 42
    assert fields["dimensions"]["value"]["units"]["temperature_2m_max"] == "°F"
    assert fields["dimensions"]["value"]["latitude"] == -36.86
    assert fields["value"]["record_id"] == row["key"]
    assert (
        "temperature_2m_max"
        in doc["sources"][fields["value"]["source"]]["call"]["options"]["daily"]
    )


def test_units_and_parallel_dates_are_required_only_on_daily_projection():
    options = {"daily": ["rain_sum"], "current": []}
    payload = {
        "forecast": {
            "latitude": 1,
            "longitude": 2,
            "timezone": "GMT",
            "daily": {"time": ["2024-01-01", "2024-01-03"], "rain_sum": [5, 7]},
            "daily_units": {},
        }
    }
    with pytest.raises(PrimitiveMappingError, match="unit"):
        openmeteo_forecast("openmeteo", "forecast.get", payload, options)
    payload["forecast"]["daily_units"]["rain_sum"] = "mm"
    with pytest.raises(PrimitiveMappingError, match="consecutive"):
        openmeteo_forecast("openmeteo", "forecast.get", payload, options)
    payload["forecast"]["current"] = {"temperature_2m": 0}
    (obs,) = openmeteo_forecast("openmeteo", "forecast.get", payload, {"daily": ["rain_sum"]})
    assert obs.value == {"temperature_2m": 0}


def test_empty_geocoder_has_a_specific_publisher_shape(settings):
    def publisher(req):
        if req.url.params["name"] == "Missing":
            return httpx.Response(200, json={"generationtime_ms": 0.2})
        return httpx.Response(200, json={"error": "nothing returned"})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:

        def query(name):
            return client.post(
                "/v1/scrape",
                json={
                    "provider": "openmeteo",
                    "capability": "geocoding.search",
                    "options": {"name": name},
                },
            )

        empty = query("Missing").raise_for_status().json()
        assert empty["data"]["count"] == 0 and empty["primitives"] == []
        assert query("Malformed").is_error
