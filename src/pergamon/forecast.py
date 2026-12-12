"""Choose daily forecasts by the publisher's local calendar."""

from __future__ import annotations

import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import JsonValue

from pergamon.intents import Route
from pergamon.places import fold
from pergamon.research import RecordCall
from pergamon.run import Pick, Run

_COUNTS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen"
).split()
_DAYS = re.compile(
    r"\b(?:over |for )?(?:the )?(?:next )?(\d+|" + "|".join(_COUNTS) + r")[- ]days?\b", re.I
)
_WEEK = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WHEN = re.compile(
    r"\b(?:(?:this|next) (?:weekend|week)|weekend|tomorrow|today|"
    r"(?:on |next )?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b",
    re.I,
)


def strip_period(text: str) -> str:
    return " ".join(_DAYS.sub("", _WHEN.sub("", text)).split())


def period(question: str) -> str | None:
    if days := _DAYS.search(question):
        number = days[1].casefold()
        return str(_COUNTS.index(number)) if number in _COUNTS else number
    if when := _WHEN.search(question):
        label = when[0].lower().removeprefix("on ")
        if label == "today" and re.search(r"\b(?:current|now)\b", question, re.I):
            return None
        return label
    if re.search(r"\b(?:forecast|outlook)\b", question, re.I) and not re.search(
        r"\b(?:current|now)\b", question, re.I
    ):
        return "7"
    return None


def plan(route: Route, question: str) -> Route:
    """Prepare the exact daily options when coordinates are known at planning time."""
    if route.kind != "weather" or not route.calls or route.calls[0].provider == "nws":
        return route
    if re.search(r"\b(?:tonight|hourly|morning|afternoon|evening|midnight|noon)\b", question, re.I):
        return Route(clarify="I can check current conditions or daily totals. Which do you need?")
    if re.search(
        r"\b(?:yesterday|last (?:week|month|year)|(?:days?|weeks?) ago)\b", question, re.I
    ):
        return Route(
            unsupported="This forecast starts today. Historical conditions are unavailable."
        )
    if len(_WHEN.findall(question)) + len(_DAYS.findall(question)) > 1 or re.search(
        r"\b(?:in \d+ days?|from now|day after tomorrow|"
        r"(?:in|for) (?:19|20)\d{2}|\d{4}-\d{2}-\d{2})\b",
        question,
        re.I,
    ):
        return Route(
            clarify="Which day, weekend or number of days starting today should I check?"
        )
    span = period(question)
    if span:
        if span.isdigit() and not 1 <= int(span) <= 16:
            return Route(unsupported="Daily forecasts are available for one to sixteen days.")
        label = f"the next {span} days including today" if span.isdigit() else span
        route.scope += f". Daily forecast for {label} in the grid's local time."
    if route.calls[0].capability == "forecast.get":
        route.calls[0] = configure(route.calls[0], question)
    return route


def configure(call: RecordCall, question: str) -> RecordCall:
    options = dict(call.options)
    if re.search(r"\bfahrenheit\b|°F\b", question, re.I):
        options["temperature_unit"] = "fahrenheit"
    elif re.search(r"\bcelsius\b|°C\b", question, re.I):
        options["temperature_unit"] = "celsius"
    if span := period(question):
        values: list[JsonValue] = [
            "temperature_2m_min",
            "temperature_2m_max",
            "precipitation_probability_max",
            "precipitation_sum",
            "rain_sum",
            "snowfall_sum",
            "wind_speed_10m_max",
        ]
        horizon = {"tomorrow": 2, "today": 1, "next week": 14, "next weekend": 14}
        count = (
            int(span) if span.isdigit() else horizon.get(span, 8 if span.startswith("next ") else 7)
        )
        options.update(current=[], daily=values, forecast_days=count, timezone="auto")
    return call.model_copy(update={"options": options})


def _dates(first: date, span: str) -> list[date]:
    weekday = first.weekday()
    if span.isdigit():
        return [first + timedelta(days=i) for i in range(int(span))]
    if span in ("today", "tomorrow"):
        return [first + timedelta(days=1 if span == "tomorrow" else 0)]
    if span.endswith(("week", "weekend")):
        monday = first - timedelta(days=weekday)
        if span.startswith("next"):
            monday += timedelta(days=7)
        start = 5 if span.endswith("weekend") else 0
        return [
            monday + timedelta(days=i)
            for i in range(start, 7)
            if monday + timedelta(days=i) >= first
        ]
    name = span.removeprefix("next ")
    if name not in _WEEK:
        return []
    offset = (_WEEK.index(name) - weekday) % 7
    if offset == 0 and span.startswith("next "):
        offset = 7
    return [first + timedelta(days=offset)]


def select_days(run: Run, records: list[Pick]) -> list[Pick]:
    span = period(run.request.question)
    if not span or not records:
        return records
    by_date: dict[date, Pick] = {}
    for pick in records:
        value = pick.record.facts.get("value")
        stamp = value.get("time") if isinstance(value, dict) else None
        if isinstance(stamp, str) and pick.record.facts.get("metric") == "weather_forecast_daily":
            by_date[date.fromisoformat(stamp)] = pick
    if not by_date:
        run.note("The publisher did not return a dated daily forecast.", incomplete=True)
        return []
    first = min(by_date)
    first_record = by_date[first]
    source = run.report.sources[first_record.source]
    grid = first_record.record.facts.get("dimensions")
    tz = grid.get("timezone") if isinstance(grid, dict) else None
    if not source.provenance or not isinstance(tz, str):
        run.note("No forecast time zone or retrieval time was available.", incomplete=True)
        return []
    try:
        day = source.provenance.fetched_at.astimezone(ZoneInfo(tz)).date()
    except (ZoneInfoNotFoundError, ValueError):
        run.note("The forecast time zone could not be verified.", incomplete=True)
        return []
    if first != day:
        run.note("The daily series does not begin on the local retrieval day.", incomplete=True)
        return []
    wanted = _dates(day, span)
    if any(day not in by_date for day in wanted) or not wanted:
        run.note("The daily series does not cover the requested window.", incomplete=True)
    if run.request.limit and len(wanted) > run.request.limit:
        wanted = wanted[: run.request.limit]
        run.note("The row limit shortened the requested forecast.", incomplete=True)
    run.note(
        "Forecast dates use the grid's local calendar. Precipitation probability is the "
        "highest hourly probability during the day."
    )
    chosen = [by_date[day] for day in wanted if day in by_date]
    for item in chosen:
        value = item.record.facts.get("value")
        if isinstance(value, dict) and any(v is None for v in value.values()):
            run.note("Some daily measurements are unavailable.", incomplete=True)
    return chosen


def select_city(run: Run, route: Route, records: list[Pick]) -> list[Pick]:
    """Avoid following a homonym or an airport when the user named a city."""
    name = str(route.calls[0].options.get("name") or "")
    city, _, region = name.partition(",")
    if not city:
        return records
    matches = [p for p in records if fold(p.record.title) == fold(city)]
    if region.strip():
        matches = [
            p
            for p in matches
            if fold(region)
            in {fold(part) for part in str(p.record.facts.get("address")).split(",")}
        ]
    if not matches:
        run.note("Could not verify a city matching the supplied region and name.", incomplete=True)
        return []
    if len(matches) > 1:
        settled = [p for p in matches if p.record.facts.get("place_type") != "PPLX"]
        if len(settled) == 1:
            return settled
        capitals = [p for p in matches if p.record.facts.get("place_type") == "PPLC"]
        if len(capitals) == 1:
            selected = capitals[0]
            run.note(
                f"Several places share this name. Showing the national capital in "
                f"{selected.record.facts.get('address')}. Specify the region if you meant "
                "another location.",
                incomplete=True,
            )
            return capitals
        run.note(
            "Several cities match. Supply a region before choosing a forecast.", incomplete=True
        )
    return matches
