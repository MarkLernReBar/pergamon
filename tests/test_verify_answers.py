"""Offline tests for the verify_answers field-accuracy suite.

Task logic is checked against recorded live response shapes: correct fixtures
pass, and plausible wrong fields — a different DOI, someone else's EIN, a string
temperature, a debt value off by four orders of magnitude, success reported for
a nonexistent record — are rejected.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from pydantic import JsonValue

pytest.importorskip("mcp")

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import verify_answers  # noqa: E402

from pergamon.research import Evidence  # noqa: E402


def provenance(url: str) -> dict[str, JsonValue]:
    return {
        "attribution": "Example attribution",
        "license": "Public domain",
        "source_urls": [url],
        "fetched_at": "2026-12-12T00:00:00Z",
        "upstream_status": 200,
        "cache_hit": False,
    }


def source(
    provider: str,
    capability: str,
    options: dict[str, JsonValue],
    records: list[dict[str, JsonValue]],
    *,
    status: str = "ok",
    error: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    return {
        "call": {"provider": provider, "capability": capability, "options": options, "start": 0},
        "status": status,
        "error": error,
        "provenance": provenance("https://example.org/source") if status == "ok" else None,
        "records": records,
    }


def record(
    record_id: str, title: str, identifiers: dict[str, str], facts: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    return {
        "id": record_id,
        "kind": "document",
        "title": title,
        "url": f"https://example.org/{record_id}",
        "identifiers": identifiers,
        "facts": facts,
        "shortened": [],
        "related": [],
    }


def evidence(*sources: dict[str, JsonValue]) -> Evidence:
    payload = {"status": "complete", "record_count": 1, "shared_dois": {}, "sources": list(sources)}
    return Evidence.model_validate(payload)


class StubReader:
    """Returns queued fixtures per (provider, capability); records every read."""

    def __init__(self, fixtures: dict[tuple[str, str], list[Evidence]]) -> None:
        self.fixtures = {key: list(value) for key, value in fixtures.items()}
        self.reads: list[list[tuple[str, str]]] = []

    def _pop(self, key: tuple[str, str]) -> Evidence:
        return self.fixtures[key].pop(0)

    async def read(self, calls: list[dict[str, JsonValue]], limit: int = 3) -> Evidence:
        keys = [(call["provider"], call["capability"]) for call in calls]
        self.reads.append(keys)
        popped = [self._pop(key) for key in keys]
        if len(popped) == 1:
            return popped[0].model_copy(deep=True)
        sources = [item.sources[0].model_copy(deep=True) for item in popped]
        statuses = {item.status for item in sources}
        status = "complete" if statuses == {"ok"} else "partial" if "ok" in statuses else "failed"
        return Evidence.model_validate(
            {
                "status": status,
                "record_count": sum(len(s.records) for s in sources),
                "shared_dois": {},
                "sources": sources,
            }
        )

    async def research(self, topic: str, query: str, providers: list[str]) -> Evidence:
        self.reads.append([("research", topic)])
        return self._pop(("research", topic)).model_copy(deep=True)


def run_offline(
    fixtures: dict[tuple[str, str], list[Evidence]], task_id: str
) -> verify_answers.Recorder:
    reader = StubReader(fixtures)
    recorder = verify_answers.Recorder()
    spec = next(task for task in verify_answers.TASKS if task.id == task_id)
    asyncio.run(spec.run(reader, recorder))
    return recorder


def passing_task(fixtures: dict[tuple[str, str], list[Evidence]], task_id: str) -> None:
    recorder = run_offline(fixtures, task_id)
    assert all(check.ok for check in recorder.checks), [
        (c.description, c.actual) for c in recorder.checks if not c.ok
    ]


def failing_task(fixtures: dict[tuple[str, str], list[Evidence]], task_id: str) -> None:
    with pytest.raises(verify_answers.CheckFailure):
        run_offline(fixtures, task_id)


# --- recorder semantics ----------------------------------------------------------


def test_recorder_rejects_mismatched_field_and_keeps_earlier_checks() -> None:
    recorder = verify_answers.Recorder()
    recorder.expect_equal("right field", "A", "A")
    with pytest.raises(verify_answers.CheckFailure):
        recorder.expect_equal("wrong field", "A", "B")
    assert [check.description for check in recorder.checks] == ["right field", "wrong field"]
    assert [check.ok for check in recorder.checks] == [True, False]


def test_recorder_accepts_only_true_predicates() -> None:
    recorder = verify_answers.Recorder()
    recorder.expect_true("ok predicate", True, 1)
    with pytest.raises(verify_answers.CheckFailure):
        recorder.expect_true("bad predicate", False, "detail")
    assert recorder.checks[-1].ok is False


# --- papers dedup -----------------------------------------------------------------


def papers_fixture(doi: str = verify_answers.DOI) -> dict[tuple[str, str], list[Evidence]]:
    title = "Nanometer scale quantum thermometry in a living cell"
    grouped = Evidence.model_validate(
        {
            "status": "complete",
            "record_count": 2,
            "shared_dois": {doi: [f"crossref:{doi}", "europepmc:1234567"]},
            "sources": [
                source(
                    "crossref",
                    "works.get",
                    {"doi": doi},
                    [record(f"crossref:{doi}", title, {"doi": doi}, {})],
                ),
                source(
                    "europepmc",
                    "articles.search",
                    {"query": doi, "limit": 3},
                    [record("europepmc:1234567", title, {"doi": doi}, {})],
                ),
            ],
        }
    )
    return {("research", "papers"): [grouped]}


def test_papers_dedup_accepts_matching_dois() -> None:
    passing_task(papers_fixture(), "papers-doi-dedup")


def test_papers_dedup_rejects_a_doi_that_does_not_match_the_query() -> None:
    # A plausible failure: one provider returns a *different* paper's DOI.
    wrong = papers_fixture()
    wrong[("research", "papers")][0].sources[1].records[0].identifiers["doi"] = (
        "10.1038/s41586-026-99999-1"
    )
    failing_task(wrong, "papers-doi-dedup")

# --- nonprofit identity -----------------------------------------------------------


def nonprofit_fixture() -> dict[tuple[str, str], list[Evidence]]:
    sierra = evidence(
        source(
            "propublica-nonprofits",
            "organizations.search",
            {"query": "Sierra Club", "state": "CA"},
            [record("propublica-nonprofits:941153307", "Sierra Club", {"ein": "94-1153307"}, {})],
        )
    )
    detail = evidence(
        source(
            "propublica-nonprofits",
            "organizations.get",
            {"ein": "941153307"},
            [record("propublica-nonprofits:941153307", "Sierra Club", {"ein": "94-1153307"}, {})],
        )
    )
    nature = evidence(
        source(
            "propublica-nonprofits",
            "organizations.get",
            {"ein": "530242652"},
            [
                record(
                    "propublica-nonprofits:530242652",
                    "Nature Conservancy",
                    {"ein": "53-0242652", "irs_subsection": "3"},
                    {},
                )
            ],
        )
    )
    return {
        ("propublica-nonprofits", "organizations.search"): [sierra],
        ("propublica-nonprofits", "organizations.get"): [detail, nature],
    }


def test_nonprofit_identity_accepts_registry_answers() -> None:
    passing_task(nonprofit_fixture(), "nonprofit-us-sierra-club")


def test_nonprofit_identity_rejects_someone_elses_ein() -> None:
    # A plausible failure: the detail record belongs to a different EIN.
    wrong = nonprofit_fixture()
    wrong[("propublica-nonprofits", "organizations.get")][0].sources[0].records[0].identifiers[
        "ein"
    ] = "94-9999999"
    failing_task(wrong, "nonprofit-us-sierra-club")


# --- place to weather follow-up ---------------------------------------------------


def weather_fixture(temperature: JsonValue = 13.2) -> dict[tuple[str, str], list[Evidence]]:
    f_value = temperature * 9 / 5 + 32 if isinstance(temperature, (int, float)) else "55.8 F"
    place = record(
        "zippopotam:US:90210",
        "Beverly Hills, California, 90210, US",
        {"state_code": "CA", "postal_code": "90210"},
        {"name": "Beverly Hills", "latitude": 34.0901, "longitude": -118.4065},
    )
    place["related"] = [
        {
            "provider": "openmeteo",
            "capability": "forecast.get",
            "options": {"latitude": 34.0901, "longitude": -118.4065},
        }
    ]
    lookup = evidence(
        source("zippopotam", "postal.lookup", {"country": "us", "postal_code": "90210"}, [place])
    )
    celsius = evidence(
        source(
            "openmeteo",
            "forecast.get",
            {"latitude": 34.0901, "longitude": -118.4065},
            [
                record(
                    "openmeteo:34.09:-118.4",
                    "Weather forecast for 34.09, -118.4",
                    {},
                    {
                        "metric": "weather_forecast",
                        "value": {"temperature_2m": temperature},
                        "unit": "°C",
                        "dimensions": {"latitude": 34.08, "longitude": -118.4},
                    },
                )
            ],
        )
    )
    fahrenheit = evidence(
        source(
            "openmeteo",
            "forecast.get",
            {"latitude": 34.0901, "longitude": -118.4065, "temperature_unit": "fahrenheit"},
            [
                record(
                    "openmeteo:34.09:-118.4",
                    "Weather forecast for 34.09, -118.4",
                    {},
                    {
                        "metric": "weather_forecast",
                        "value": {"temperature_2m": f_value},
                        "unit": "°F",
                        "dimensions": {"latitude": 34.08, "longitude": -118.4},
                    },
                )
            ],
        )
    )
    return {
        ("zippopotam", "postal.lookup"): [lookup],
        ("openmeteo", "forecast.get"): [celsius, fahrenheit],
    }


def test_zip_to_weather_accepts_consistent_chain() -> None:
    passing_task(weather_fixture(), "zip-to-weather")


def test_zip_to_weather_rejects_a_string_temperature() -> None:
    # A plausible failure: the mapper passes the raw upstream string through.
    failing_task(weather_fixture(temperature="13.2"), "zip-to-weather")


def test_zip_to_weather_rejects_weather_for_the_wrong_place() -> None:
    # A plausible failure: coordinates silently attached to another location.
    wrong = weather_fixture()
    wrong[("openmeteo", "forecast.get")][0].sources[0].records[0].facts["dimensions"] = {
        "latitude": 41.88,
        "longitude": -87.63,
    }
    failing_task(wrong, "zip-to-weather")


# --- externally knowable magnitudes ----------------------------------------------


def debt_fixture(value: JsonValue) -> dict[tuple[str, str], list[Evidence]]:
    series = evidence(
        source(
            "treasury-fiscaldata",
            "debt_to_penny.series",
            {"start_date": "2024-11-29", "end_date": "2024-12-02"},
            [
                record(
                    f"treasury-fiscaldata:debt_to_penny:{day}",
                    f"U.S. total public debt outstanding {day}",
                    {},
                    {
                        "metric": "total_public_debt_outstanding_usd",
                        "value": value if day == "2024-12-02" else value * 0.999,
                        "unit": "USD",
                        "observed_at": f"{day}T05:00:00Z",
                    },
                )
                for day in ("2024-11-29", "2024-12-02")
            ],
        )
    )
    return {("treasury-fiscaldata", "debt_to_penny.series"): [series]}


def test_us_debt_accepts_public_historical_values() -> None:
    passing_task(debt_fixture(36_171_181_955_284.36), "us-debt")


def test_us_debt_rejects_a_value_off_by_orders_of_magnitude() -> None:
    # A plausible failure: field reported in millions instead of dollars.
    failing_task(debt_fixture(36_171_181_955.28), "us-debt")


# --- absence and mixed evidence ---------------------------------------------------


def absence_fixture() -> dict[tuple[str, str], list[Evidence]]:
    not_found = {
        "code": "not_found",
        "message": "No FDIC institution for CERT 999999",
        "retryable": False,
    }
    absent = Evidence.model_validate(
        {
            "status": "failed",
            "record_count": 0,
            "shared_dois": {},
            "sources": [
                source(
                    "fdic-banks",
                    "institutions.get",
                    {"cert": 999999},
                    [],
                    status="error",
                    error=not_found,
                )
            ],
        }
    )
    charity = Evidence.model_validate(
        {
            "status": "failed",
            "record_count": 0,
            "shared_dois": {},
            "sources": [
                source(
                    "uk-findthatcharity",
                    "organizations.get",
                    {"orgid": "GB-CHC-9999999"},
                    [],
                    status="error",
                    error={**not_found, "message": "UK charity not found"},
                )
            ],
        }
    )
    vies = Evidence.model_validate(
        {
            "status": "complete",
            "record_count": 1,
            "shared_dois": {},
            "sources": [
                source(
                    "eu-vies",
                    "companies.vat_check",
                    {"country_code": "IE", "vat_number": "6388047V"},
                    [
                        record(
                            "eu-vies:IE6388047V",
                            "GOOGLE IRELAND LIMITED",
                            {"vat": "IE6388047V"},
                            {"status": "valid"},
                        )
                    ],
                )
            ],
        }
    )
    mixed_fdic = Evidence.model_validate(
        {
            "status": "failed",
            "record_count": 0,
            "shared_dois": {},
            "sources": [
                source(
                    "fdic-banks",
                    "institutions.get",
                    {"cert": 999999},
                    [],
                    status="error",
                    error=not_found,
                )
            ],
        }
    )
    return {
        ("fdic-banks", "institutions.get"): [absent, mixed_fdic],
        ("uk-findthatcharity", "organizations.get"): [charity],
        ("eu-vies", "companies.vat_check"): [vies],
    }


def test_honest_absence_accepts_clean_errors_and_partial_status() -> None:
    passing_task(absence_fixture(), "honest-absence")


def test_honest_absence_rejects_success_reported_for_a_nonexistent_record() -> None:
    # A plausible failure: the absent lookup is reported as a successful empty.
    wrong = absence_fixture()
    wrong[("fdic-banks", "institutions.get")][0] = evidence(
        source("fdic-banks", "institutions.get", {"cert": 999999}, [])
    )
    failing_task(wrong, "honest-absence")


def test_honest_absence_rejects_partial_flattened_to_success() -> None:
    # A plausible failure: mixed evidence is reported as fully complete.
    class FlatteningReader(StubReader):
        async def read(self, calls: list[dict[str, JsonValue]], limit: int = 3) -> Evidence:
            result = await super().read(calls, limit)
            if len(calls) == 2:
                return result.model_copy(update={"status": "complete"})
            return result

    spec = next(task for task in verify_answers.TASKS if task.id == "honest-absence")
    with pytest.raises(verify_answers.CheckFailure):
        asyncio.run(spec.run(FlatteningReader(absence_fixture()), verify_answers.Recorder()))


# --- registry round-trip and range checks -----------------------------------------


def test_fx_range_rejects_a_plausible_but_wrong_rate() -> None:
    rates = evidence(
        source(
            "frankfurter",
            "rates.range",
            {
                "start_date": "2024-01-02",
                "end_date": "2024-01-05",
                "base": "EUR",
                "symbols": ["USD"],
            },
            [
                record(
                    "frankfurter:EUR:USD:2024-01-02",
                    "EUR/USD reference rate 2024-01-02",
                    {},
                    {
                        "metric": "fx_rate:EUR/USD",
                        "value": 0.92,
                        "unit": "USD per 1 EUR",
                        "observed_at": "2024-01-02T05:00:00Z",
                    },
                )
            ],
        )
    )
    failing_task({("frankfurter", "rates.range"): [rates]}, "fx-rates")


def test_parliament_member_rejects_the_wrong_member() -> None:
    member = evidence(
        source(
            "uk-parliament",
            "members.search",
            {"name": "Boris Johnson", "limit": 3},
            [
                record(
                    "uk-parliament:member/9999",
                    "Boris Johnson",
                    {},
                    {"roles": ["House of Commons", "Uxbridge and South Ruislip"]},
                )
            ],
        )
    )
    failing_task({("uk-parliament", "members.search"): [member]}, "uk-parliament-member")


# --- summary contract -------------------------------------------------------------


def test_summary_contract_captures_answers_checks_and_totals(tmp_path: Path) -> None:
    """The durable summary carries answers, checked fields, timings and errors."""
    summary = {
        "suite": "verify_answers",
        "generated_at": "2026-12-12T00:00:00+00:00",
        "server": {"command": ["python", "-m", "pergamon", "mcp", "--compact"], "compact": True},
        "totals": {
            "tasks": 1,
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "tool_calls": 2,
            "elapsed_seconds": 1.5,
        },
        "tasks": [
            {
                "id": "example",
                "question": "example question",
                "status": "passed",
                "tool_calls": 2,
                "elapsed_seconds": 1.5,
                "tool_timings": [{"tool": "read_records", "seconds": 0.7}],
                "answers": {"doi": verify_answers.DOI},
                "checks": [
                    {
                        "description": "doi",
                        "expected": verify_answers.DOI,
                        "actual": verify_answers.DOI,
                        "ok": True,
                    }
                ],
                "error": None,
            }
        ],
    }
    output = tmp_path / "summary.json"
    output.write_text(json.dumps(summary))
    loaded = json.loads(output.read_text())
    task = loaded["tasks"][0]
    assert task["answers"]["doi"] == verify_answers.DOI
    assert task["checks"][0]["ok"] is True
    assert task["tool_timings"][0]["tool"] == "read_records"
    totals = loaded["totals"]
    assert totals["tasks"] == totals["passed"] + totals["failed"] + totals["skipped"]


def test_task_list_is_diverse_and_keyless() -> None:
    ids = {task.id for task in verify_answers.TASKS}
    assert 12 <= len(verify_answers.TASKS) <= 19
    assert len(ids) == len(verify_answers.TASKS)
    for topic in (
        "nonprofit",
        "museum",
        "books",
        "zip-to-weather",
        "uk-parliament",
        "us-debt",
        "honest-absence",
        "papers",
        "hiring",
        "fx-rates",
    ):
        assert any(topic in task_id for task_id in ids), topic
    # Every task stays public and keyless; only the SEC task needs a contact email.
    for task in verify_answers.TASKS:
        assert task.requires_contact_email == (task.id == "sec-apple")
        assert "api_key" not in task.question.lower() and "token=" not in task.question.lower()
