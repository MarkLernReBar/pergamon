"""Independent, opt-in adjudication of the four documented field misses.

Run after a live suite run, against that run's raw responses:

    uv run python scripts/acceptance/adjudicate.py --raw DIR --output FILE

The auditor reads only the frozen suite's open expectations and four raw
answers, re-queries fixed public HTTPS publishers, and compares the values
selected into each answer row. It never edits the suite or the primary
assessor. The exit status is 0 only when every selected field in all four
answers is independently corroborated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, JsonValue, ValidationError

MISSES = ("places-04", "places-05", "banking-09", "economics-09")
SUCCESS = frozenset({"confirmed", "confirmed-with-revision"})
PUBLISHERS = frozenset(
    {
        "api.zippopotam.us",
        "api.open-meteo.com",
        "historical-forecast-api.open-meteo.com",
        "api.fdic.gov",
        "api.worldbank.org",
    }
)
ZIPPOPOTAM = "https://api.zippopotam.us"
FORECAST = "https://api.open-meteo.com/v1/forecast"
HISTORICAL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
FDIC = "https://api.fdic.gov/banks/institutions"
WORLDBANK = "https://api.worldbank.org/v2"
USER_AGENT = "pergamon-supplemental-field-auditor/1"
TOLERANCE = 1e-9


class AdjudicationError(Exception):
    """An honest stop: wrong shape, wrong publisher or no authority record."""


Status = Literal["confirmed", "confirmed-with-revision", "diverged", "failed"]


class Finding(BaseModel):
    name: str
    ok: bool
    report: JsonValue = None
    independent: JsonValue = None


class CaseAudit(BaseModel):
    id: str
    status: Status
    why: str
    checks: list[Finding] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    suite: dict[str, JsonValue] | None = None

    @property
    def corroborated(self) -> bool:
        return self.status in SUCCESS


class Audit(BaseModel):
    auditor: str = "supplemental-field-adjudicator/v1"
    questions_sha256: str
    cases: list[CaseAudit]

    @property
    def confirmed(self) -> int:
        return sum(case.status in SUCCESS for case in self.cases)

    @property
    def diverged(self) -> int:
        return sum(case.status == "diverged" for case in self.cases)

    @property
    def failed(self) -> int:
        return sum(case.status == "failed" for case in self.cases)

    @property
    def exit_code(self) -> int:
        complete = len(self.cases) == len(MISSES) and {c.id for c in self.cases} == set(MISSES)
        return 0 if complete and all(case.corroborated for case in self.cases) else 1


class Cell(BaseModel):
    value: JsonValue
    source: int
    record_id: str
    path: str


class Row(BaseModel):
    key: str
    fields: dict[str, Cell]


class Call(BaseModel):
    provider: str
    capability: str
    options: dict[str, JsonValue] = Field(default_factory=dict)


class Provenance(BaseModel):
    source_urls: list[str] = Field(default_factory=list)
    fetched_at: datetime


class Source(BaseModel):
    call: Call
    status: str
    provenance: Provenance | None = None


class RawReport(BaseModel):
    status: str
    sources: list[Source]
    rows: list[Row]


class Evidence:
    def __init__(self) -> None:
        self.checks: list[Finding] = []
        self.references: list[str] = []

    def see(self, url: str) -> None:
        if url not in self.references:
            self.references.append(url)

    def check(
        self,
        name: str,
        ok: bool,
        report: JsonValue = None,
        independent: JsonValue = None,
    ) -> None:
        self.checks.append(Finding(name=name, ok=bool(ok), report=report, independent=independent))


@dataclass(frozen=True)
class Surface:
    label: str
    url: str
    time: str
    value: float
    unit: str
    timezone: str
    latitude: float
    longitude: float


def endpoint(base: str, **params: object) -> str:
    query = urlencode({key: str(value) for key, value in params.items()})
    return f"{base}?{query}" if query else base


def fetch(client: httpx.Client, url: str) -> JsonValue:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname not in PUBLISHERS
        or parts.username
        or parts.password
    ):
        raise AdjudicationError("refused a URL outside the fixed public publishers")
    response = client.get(url)
    if response.status_code != 200:
        raise AdjudicationError(f"{parts.hostname} returned HTTP {response.status_code}")
    try:
        payload: JsonValue = response.json()
    except ValueError as exc:
        raise AdjudicationError(f"{parts.hostname} returned a non-JSON body") from exc
    return payload


def number(value: JsonValue, name: str) -> float:
    if isinstance(value, bool):
        raise AdjudicationError(f"{name} is not a finite number")
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError as exc:
            raise AdjudicationError(f"{name} is not a finite number") from exc
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise AdjudicationError(f"{name} is not a finite number")
    return float(value)


def text(value: JsonValue, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AdjudicationError(f"{name} is not text")
    return value


def mapping(value: JsonValue, name: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise AdjudicationError(f"{name} is not an object")
    return value


def close(left: float, right: float, tolerance: float = TOLERANCE) -> bool:
    return abs(left - right) <= tolerance


def selected_row(report: RawReport, provider: str) -> tuple[int, Row]:
    """The one selected row from a provider, with the source it cites."""
    indexes = {i for i, source in enumerate(report.sources) if source.call.provider == provider}
    if not indexes:
        raise AdjudicationError(f"raw answer has no {provider} source")
    found: dict[str, tuple[int, Row]] = {}
    for row in report.rows:
        cited = {cell.source for cell in row.fields.values()} & indexes
        for index in sorted(cited):
            found[row.key] = (index, row)
    if len(found) != 1:
        raise AdjudicationError(f"raw answer has {len(found)} selected rows from {provider}")
    return next(iter(found.values()))


def cell(row: Row, name: str) -> JsonValue:
    if name not in row.fields:
        raise AdjudicationError(f"selected row lacks field {name}")
    return row.fields[name].value


def suite_checks(suite_case: dict[str, JsonValue] | None, host: str) -> list[dict[str, JsonValue]]:
    if not suite_case:
        return []
    expected = suite_case.get("expect")
    if not isinstance(expected, list):
        return []
    for item in expected:
        if isinstance(item, dict) and item.get("host") == host:
            checks = item.get("checks")
            if isinstance(checks, list):
                return [check for check in checks if isinstance(check, dict)]
    return []


def suite_value(
    suite_case: dict[str, JsonValue] | None,
    host: str,
    path: str,
    op: str,
) -> JsonValue:
    for check in suite_checks(suite_case, host):
        if check.get("path") == path and check.get("op") == op:
            return check.get("value")
    return None


def block_surface(payload: JsonValue, block: str, label: str, url: str) -> Surface | None:
    if not isinstance(payload, dict):
        return None
    values = payload.get(block)
    units = payload.get(f"{block}_units")
    if not isinstance(values, dict) or not isinstance(units, dict):
        return None
    try:
        return Surface(
            label=label,
            url=url,
            time=text(values.get("time"), "time"),
            value=number(values.get("temperature_2m"), "temperature_2m"),
            unit=text(units.get("temperature_2m"), "unit"),
            timezone=text(payload.get("timezone"), "timezone"),
            latitude=number(payload.get("latitude"), "latitude"),
            longitude=number(payload.get("longitude"), "longitude"),
        )
    except AdjudicationError:
        return None


def series_surface(payload: JsonValue, label: str, url: str, slot: str) -> Surface | None:
    if not isinstance(payload, dict):
        return None
    series = payload.get("minutely_15")
    units = payload.get("minutely_15_units")
    if not isinstance(series, dict) or not isinstance(units, dict):
        return None
    times = series.get("time")
    values = series.get("temperature_2m")
    if not isinstance(times, list) or not isinstance(values, list) or slot not in times:
        return None
    index = times.index(slot)
    if index >= len(values):
        return None
    try:
        return Surface(
            label=label,
            url=url,
            time=slot,
            value=number(values[index], "temperature_2m"),
            unit=text(units.get("temperature_2m"), "unit"),
            timezone=text(payload.get("timezone"), "timezone"),
            latitude=number(payload.get("latitude"), "latitude"),
            longitude=number(payload.get("longitude"), "longitude"),
        )
    except AdjudicationError:
        return None


def exact_surfaces(
    client: httpx.Client,
    latitude: float,
    longitude: float,
    slot: str,
    timezone: str,
    reported: float,
    evidence: Evidence,
) -> list[Surface]:
    """Surfaces for the exact 15-minute slot; no other slot is ever substituted."""
    surfaces: list[Surface] = []
    current_url = endpoint(
        FORECAST,
        latitude=latitude,
        longitude=longitude,
        forecast_days=7,
        timezone="auto",
        temperature_unit="celsius",
        current="temperature_2m",
    )
    evidence.see(current_url)
    current = block_surface(fetch(client, current_url), "current", "fresh-current", current_url)
    if current is not None and current.time == slot:
        surfaces.append(current)
        if close(current.value, reported):
            return surfaces

    slot_date = date.fromisoformat(slot[:10])
    days = (datetime.now(UTC).date() - slot_date).days
    if 0 <= days <= 91:
        history_url = endpoint(
            FORECAST,
            latitude=latitude,
            longitude=longitude,
            minutely_15="temperature_2m",
            past_days=days + 1,
            forecast_days=1,
            timezone=timezone,
            temperature_unit="celsius",
        )
        evidence.see(history_url)
        history = series_surface(
            fetch(client, history_url), "forecast-history", history_url, slot
        )
        if history is not None:
            surfaces.append(history)
            if close(history.value, reported):
                return surfaces

    if not any(close(surface.value, reported) for surface in surfaces):
        archive_url = endpoint(
            HISTORICAL,
            latitude=latitude,
            longitude=longitude,
            minutely_15="temperature_2m",
            start_date=slot_date.isoformat(),
            end_date=slot_date.isoformat(),
            timezone=timezone,
            temperature_unit="celsius",
        )
        evidence.see(archive_url)
        archive = series_surface(
            fetch(client, archive_url), "historical-archive", archive_url, slot
        )
        if archive is not None:
            surfaces.append(archive)
    return surfaces


def describe(surfaces: list[Surface]) -> dict[str, JsonValue]:
    return {
        surface.label: {
            "time": surface.time,
            "value": surface.value,
            "unit": surface.unit,
            "timezone": surface.timezone,
            "latitude": surface.latitude,
            "longitude": surface.longitude,
        }
        for surface in surfaces
    }


def audit_place(
    case_id: str,
    report: RawReport,
    suite_case: dict[str, JsonValue] | None,
    client: httpx.Client,
    evidence: Evidence,
) -> CaseAudit:
    postal_index, postal_row = selected_row(report, "zippopotam")
    postal_identifiers = mapping(cell(postal_row, "identifiers"), "identifiers")
    postal = text(postal_identifiers.get("postal_code"), "postal_code")
    country = report.sources[postal_index].call.options.get("country")
    country = text(country, "country") if country else "US"
    city = text(cell(postal_row, "name"), "name")
    state = text(postal_identifiers.get("state_code"), "state_code")
    postal_latitude = number(cell(postal_row, "latitude"), "latitude")
    postal_longitude = number(cell(postal_row, "longitude"), "longitude")

    postal_url = f"{ZIPPOPOTAM}/{country.lower()}/{postal}"
    evidence.see(postal_url)
    payload = fetch(client, postal_url)
    places = payload.get("places") if isinstance(payload, dict) else None
    if not isinstance(places, list) or not places or not isinstance(places[0], dict):
        raise AdjudicationError(f"Zippopotam returned no place for postal code {postal}")
    place = places[0]
    place_city = text(place.get("place name"), "place name")
    place_state = text(place.get("state abbreviation"), "state abbreviation")
    place_latitude = number(place.get("latitude"), "latitude")
    place_longitude = number(place.get("longitude"), "longitude")
    evidence.check("postal.city", place_city.casefold() == city.casefold(), city, place_city)
    evidence.check("postal.state", place_state.casefold() == state.casefold(), state, place_state)
    coordinates_match = close(postal_latitude, place_latitude, 1e-6) and close(
        postal_longitude, place_longitude, 1e-6
    )
    evidence.check(
        "postal.coordinates",
        coordinates_match,
        [postal_latitude, postal_longitude],
        [place_latitude, place_longitude],
    )

    weather_index, weather_row = selected_row(report, "openmeteo")
    value = mapping(cell(weather_row, "value"), "value")
    dimensions = mapping(cell(weather_row, "dimensions"), "dimensions")
    units = mapping(dimensions.get("units"), "dimensions.units")
    reported = number(value.get("temperature_2m"), "temperature_2m")
    slot = text(value.get("time"), "time")
    interval = number(value.get("interval"), "interval")
    unit = text(cell(weather_row, "unit"), "unit")
    observed_at = text(cell(weather_row, "observed_at"), "observed_at")
    timezone = text(dimensions.get("timezone"), "timezone")
    latitude = number(dimensions.get("latitude"), "latitude")
    longitude = number(dimensions.get("longitude"), "longitude")
    reported_unit = text(units.get("temperature_2m"), "units.temperature_2m")
    options = report.sources[weather_index].call.options
    request_latitude = number(options.get("latitude"), "call latitude")
    request_longitude = number(options.get("longitude"), "call longitude")

    evidence.check(
        "weather.location-from-postal-record",
        close(request_latitude, place_latitude, 1e-6)
        and close(request_longitude, place_longitude, 1e-6),
        [request_latitude, request_longitude],
        [place_latitude, place_longitude],
    )
    local = datetime.fromisoformat(slot)
    observed = datetime.fromisoformat(observed_at)
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=ZoneInfo(timezone))
    provenance = report.sources[weather_index].provenance
    if provenance is None:
        raise AdjudicationError("weather source has no retrieval provenance")
    fetched_at = provenance.fetched_at
    gap = fetched_at - observed.astimezone(UTC)
    evidence.check("weather.interval", interval == 900, interval, 900)
    evidence.check("weather.15-minute-slot", local.minute % 15 == 0, slot, local.minute)
    evidence.check("weather.selected-timestamp", observed_at[:16] == slot, observed_at, slot)
    evidence.check(
        "weather.retrieval-window",
        timedelta(minutes=-1) <= gap <= timedelta(minutes=60),
        observed_at,
        fetched_at.isoformat(),
    )

    surfaces = exact_surfaces(
        client, request_latitude, request_longitude, slot, timezone, reported, evidence
    )
    aligned = [
        surface
        for surface in surfaces
        if surface.time == slot
        and surface.timezone == timezone
        and surface.unit == unit == reported_unit
        and close(surface.latitude, latitude, 0.01)
        and close(surface.longitude, longitude, 0.01)
    ]
    if not aligned:
        exact = [surface for surface in surfaces if surface.time == slot]
        if exact:
            raise AdjudicationError(
                f"Open-Meteo has an exact-slot record for {slot}, but its grid, timezone or "
                f"unit no longer matches the report: {json.dumps(describe(exact))}"
            )
        raise AdjudicationError(
            f"no Open-Meteo 15-minute record for the exact slot {slot} on the report grid "
            f"in {timezone} at {unit}; surfaces seen: {json.dumps(describe(surfaces))}; "
            "no other slot was substituted"
        )

    match = next((surface for surface in aligned if close(surface.value, reported)), None)
    best = match or aligned[0]
    evidence.check(
        "weather.grid",
        close(best.latitude, latitude, 0.01) and close(best.longitude, longitude, 0.01),
        [latitude, longitude],
        [best.latitude, best.longitude],
    )
    evidence.check("weather.timezone", best.timezone == timezone, timezone, best.timezone)
    evidence.check("weather.unit", best.unit == unit, unit, best.unit)
    evidence.check("weather.exact-slot", best.time == slot, slot, best.time)
    evidence.check("weather.temperature", match is not None, reported, best.value)

    static_ok = all(check.ok for check in evidence.checks if check.name != "weather.temperature")
    revised = [surface for surface in aligned if not close(surface.value, reported)]
    if match is not None and static_ok:
        status: Status = "confirmed-with-revision" if revised else "confirmed"
        why = (
            f"ZIP {postal} is {place_city}, {place_state}; Open-Meteo reports {best.value} °C "
            f"for the exact {slot} slot in {timezone} on the report grid, matching the selected "
            f"row ({reported} °C)."
        )
        if revised:
            why += " Another provider surface for the same slot differs: " + json.dumps(
                {surface.label: surface.value for surface in revised}
            )
    else:
        status = "diverged"
        why = (
            f"Selected row reports {reported} {unit} for {slot} in {timezone}, but Open-Meteo's "
            f"exact-slot values are {json.dumps({s.label: s.value for s in aligned})}; "
            f"city/state {city}, {state} independently resolved to {place_city}, {place_state}."
        )

    journal: dict[str, JsonValue] | None = None
    if suite_case is not None:
        journal = {}
        near = next(
            (
                check
                for check in suite_checks(suite_case, "api.open-meteo.com")
                if check.get("op") == "near"
            ),
            None,
        )
        if near is not None:
            target = number(near.get("value"), "suite target")
            tolerance = number(near.get("tolerance"), "suite tolerance")
            reproduced = close(target, best.value, tolerance)
            journal["temperature_target"] = target
            journal["temperature_tolerance"] = tolerance
            journal["target_reproduced_at_slot"] = reproduced
            journal["provider_value_at_slot"] = best.value
            journal["reading"] = (
                "suite target also holds at the report's exact slot"
                if reproduced
                else "suite target is time-specific and does not hold at the report's exact slot"
            )
        gold_city = suite_value(suite_case, "api.zippopotam.us", "facts.name", "eq")
        if isinstance(gold_city, str):
            journal["city_match"] = gold_city.casefold() == city.casefold()

    return CaseAudit(
        id=case_id,
        status=status,
        why=why,
        checks=evidence.checks,
        references=evidence.references,
        suite=journal,
    )


def fdic_record(payload: JsonValue) -> dict[str, JsonValue]:
    if not isinstance(payload, dict):
        raise AdjudicationError("FDIC response is not an object")
    data = payload.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise AdjudicationError("FDIC returned no institution for the certificate")
    record = data[0].get("data")
    if not isinstance(record, dict):
        raise AdjudicationError("FDIC institution record is not an object")
    return record


def audit_bank(
    case_id: str,
    report: RawReport,
    suite_case: dict[str, JsonValue] | None,
    client: httpx.Client,
    evidence: Evidence,
) -> CaseAudit:
    row = selected_row(report, "fdic-banks")[1]
    cert = text(cell(row, "certificate_number"), "certificate_number")
    name = text(cell(row, "name"), "name")
    bank_rssd = text(cell(row, "federal_reserve_rssd_id"), "federal_reserve_rssd_id")
    parent_rssd = text(cell(row, "holding_company_rssd_id"), "holding_company_rssd_id")
    headquarters = text(cell(row, "headquarters"), "headquarters")

    url = endpoint(
        FDIC,
        filters=f"CERT:{cert}",
        fields="CERT,NAME,CITY,STALP,FED_RSSD,RSSDHCR,NAMEHCR,ACTIVE",
        limit=1,
        format="json",
    )
    evidence.see(url)
    record = fdic_record(fetch(client, url))
    provider_cert = str(record.get("CERT", ""))
    provider_name = text(record.get("NAME"), "NAME")
    provider_bank_rssd = str(record.get("FED_RSSD", ""))
    provider_parent_rssd = str(record.get("RSSDHCR", ""))
    provider_city = text(record.get("CITY"), "CITY")
    provider_state = text(record.get("STALP"), "STALP")
    city, _, state = headquarters.partition(",")

    evidence.check("bank.certificate", provider_cert == cert, cert, provider_cert)
    evidence.check("bank.name", provider_name.casefold() == name.casefold(), name, provider_name)
    evidence.check(
        "bank.fed_rssd", provider_bank_rssd == bank_rssd, bank_rssd, provider_bank_rssd
    )
    evidence.check(
        "bank.holding_company_rssd",
        provider_parent_rssd == parent_rssd,
        parent_rssd,
        provider_parent_rssd,
    )
    distinct = (
        bool(provider_bank_rssd)
        and bool(provider_parent_rssd)
        and provider_bank_rssd != provider_parent_rssd
    )
    evidence.check(
        "bank.distinct_rssd",
        distinct,
        [bank_rssd, parent_rssd],
        [provider_bank_rssd, provider_parent_rssd],
    )
    evidence.check(
        "bank.headquarters_city",
        provider_city.casefold() == city.strip().casefold(),
        city.strip(),
        provider_city,
    )
    evidence.check(
        "bank.headquarters_state",
        provider_state.casefold() == state.strip().casefold(),
        state.strip(),
        provider_state,
    )

    journal: dict[str, JsonValue] | None = None
    if suite_case is not None:
        gold = suite_value(suite_case, "api.fdic.gov", "identifiers.fdic_rssd_id", "eq")
        gold_text = str(gold) if gold is not None else None
        column = (
            "RSSDHCR"
            if gold_text == provider_parent_rssd
            else "FED_RSSD"
            if gold_text == provider_bank_rssd
            else None
        )
        journal = {
            "suite_fdic_rssd_id": gold_text,
            "provider_FED_RSSD": provider_bank_rssd,
            "provider_RSSDHCR": provider_parent_rssd,
            "suite_value_reads": column,
            "reading": (
                "suite value is the parent holding-company RSSD, not the bank's FED_RSSD"
                if column == "RSSDHCR"
                else "suite value matches the bank's FED_RSSD"
                if column == "FED_RSSD"
                else "suite value matches neither field"
            ),
        }

    ok = all(check.ok for check in evidence.checks)
    status: Status = "confirmed" if ok else "diverged"
    why = (
        f"FDIC certificate {cert} is {provider_name}: bank FED_RSSD {provider_bank_rssd}, "
        f"parent holding-company RSSDHCR {provider_parent_rssd}. The selected row cites both "
        "identifiers distinctly"
        + (", matching the report." if ok else ", which disagrees with the report.")
    )
    return CaseAudit(
        id=case_id,
        status=status,
        why=why,
        checks=evidence.checks,
        references=evidence.references,
        suite=journal,
    )


def audit_economics(
    case_id: str,
    report: RawReport,
    suite_case: dict[str, JsonValue] | None,
    client: httpx.Client,
    evidence: Evidence,
) -> CaseAudit:
    row = selected_row(report, "worldbank")[1]
    identifiers = mapping(cell(row, "identifiers"), "identifiers")
    dimensions = mapping(cell(row, "dimensions"), "dimensions")
    series = text(identifiers.get("indicator"), "identifiers.indicator")
    country = text(dimensions.get("country"), "dimensions.country")
    observed_at = text(cell(row, "observed_at"), "observed_at")
    year = observed_at[:4]
    if not year.isdigit() or len(year) != 4:
        raise AdjudicationError("selected observation lacks a four-digit year")
    reported = number(cell(row, "value"), "value")
    row_id = text(cell(row, "id"), "id")

    url = endpoint(
        f"{WORLDBANK}/country/{country}/indicator/{series}",
        date=year,
        format="json",
        per_page=100,
        page=1,
    )
    evidence.see(url)
    payload = fetch(client, url)
    if not isinstance(payload, list) or len(payload) != 2 or not isinstance(payload[1], list):
        raise AdjudicationError("World Bank response shape changed or returned no series")
    entries = payload[1]
    if not entries or not isinstance(entries[0], dict):
        raise AdjudicationError("World Bank returned no observation for the series")
    entry = entries[0]
    indicator = mapping(entry.get("indicator"), "indicator")
    provider_series = text(indicator.get("id"), "indicator.id")
    provider_country = text(mapping(entry.get("country"), "country").get("id"), "country.id")
    provider_date = text(entry.get("date"), "date")
    provider_value = number(entry.get("value"), "value")

    evidence.check("worldbank.series", provider_series == series, series, provider_series)
    evidence.check("worldbank.country", provider_country == country, country, provider_country)
    evidence.check("worldbank.date", provider_date == year, year, provider_date)
    evidence.check("worldbank.value", close(provider_value, reported), reported, provider_value)
    evidence.check("report.id_series", series in row_id, row_id, series)
    evidence.check("report.id_country", country in row_id, row_id, country)
    evidence.check("report.id_date", year in row_id, row_id, year)

    journal: dict[str, JsonValue] | None = None
    if suite_case is not None:
        gold = suite_value(suite_case, "api.worldbank.org", "id", "eq")
        gold_text = str(gold) if gold is not None else None
        carries_series = gold_text is not None and series in gold_text
        journal = {
            "suite_record_id": gold_text,
            "series_id": series,
            "series_id_in_suite_id": carries_series,
            "reading": (
                "suite id carries the indicator series"
                if carries_series
                else "legacy suite id omits the indicator series and collides across indicators"
            ),
        }

    ok = all(check.ok for check in evidence.checks)
    status: Status = "confirmed" if ok else "diverged"
    why = (
        f"World Bank {series} for {country} in {year} is {provider_value:,.0f}; "
        f"the selected row reports {reported:,.0f}"
        + (" and matches." if ok else ", which disagrees.")
        + f" The row id {row_id} carries the series, country and date."
    )
    return CaseAudit(
        id=case_id,
        status=status,
        why=why,
        checks=evidence.checks,
        references=evidence.references,
        suite=journal,
    )


def audit_case(
    case_id: str,
    raw: Path,
    suites: dict[str, dict[str, JsonValue]],
    client: httpx.Client,
) -> CaseAudit:
    evidence = Evidence()
    try:
        path = raw / f"{case_id}.json"
        if not path.is_file():
            raise AdjudicationError("raw response for this case is absent")
        report = RawReport.model_validate_json(path.read_bytes())
        if report.status != "complete":
            raise AdjudicationError(f"raw answer status is {report.status}")
        suite_case = suites.get(case_id)
        if case_id.startswith("places-"):
            return audit_place(case_id, report, suite_case, client, evidence)
        if case_id == "banking-09":
            return audit_bank(case_id, report, suite_case, client, evidence)
        return audit_economics(case_id, report, suite_case, client, evidence)
    except (
        AdjudicationError,
        httpx.HTTPError,
        ValidationError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
    ) as exc:
        return CaseAudit(
            id=case_id,
            status="failed",
            why=f"{type(exc).__name__}: {exc}",
            checks=evidence.checks,
            references=evidence.references,
        )


def audit_directory(raw: Path, questions: Path, client: httpx.Client) -> Audit:
    payload = json.loads(questions.read_bytes())
    if not isinstance(payload, list):
        raise AdjudicationError("frozen questions file is not a list")
    suites = {
        str(item["id"]): item
        for item in payload
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    cases = [audit_case(case_id, raw, suites, client) for case_id in MISSES]
    return Audit(
        questions_sha256=hashlib.sha256(questions.read_bytes()).hexdigest(),
        cases=cases,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True, help="Directory of raw answers")
    parser.add_argument("--output", type=Path, required=True, help="Audit JSON to write")
    parser.add_argument(
        "--suite",
        type=Path,
        default=Path(__file__).with_name("cases"),
        help="Frozen suite directory",
    )
    args = parser.parse_args(argv)
    with httpx.Client(
        timeout=httpx.Timeout(30.0),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        audit = audit_directory(args.raw, args.suite / "questions.json", client)
    counts = {
        "confirmed": audit.confirmed,
        "diverged": audit.diverged,
        "failed": audit.failed,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {**audit.model_dump(mode="json"), **counts}, ensure_ascii=False, indent=2
        )
        + "\n"
    )
    print(
        json.dumps(
            {
                "auditor": audit.auditor,
                "cases": {case.id: case.status for case in audit.cases},
                **counts,
            },
            ensure_ascii=False,
        )
    )
    return audit.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
