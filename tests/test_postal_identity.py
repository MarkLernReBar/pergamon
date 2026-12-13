"""Keep distinct localities sharing one code addressable in reports and refreshes."""

import csv
import io
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.questions import Report
from pergamon.tables import csv_lines

QUESTION = "Which places share postcode 1800 in Belgium?"
WEATHER = "What is the current temperature for postcode 1800 in Belgium?"


def query(api: TestClient, question: str, **options) -> Report:
    result = api.post("/v1/ask", json={"question": question, **options})
    result.raise_for_status()
    return Report.model_validate_json(result.content)


@pytest.fixture
def shared(settings):
    urls = []
    localities = [
        {"place name": "Vilvoorde Peutie", "latitude": "50.93", "longitude": "4.46"},
        {"place name": "Vilvoorde", "latitude": "50.93", "longitude": "4.42"},
    ]

    def respond(request):
        urls.append(str(request.url))
        assert request.url.path == "/be/1800"
        return httpx.Response(
            200, json={"country abbreviation": "BE", "post code": "1800", "places": localities}
        )

    app = create_app(
        settings.model_copy(update={"enable_ask": True}),
        http_transport=httpx.MockTransport(respond),
        resolve_dns=False,
    )
    with TestClient(app) as client:
        yield client, localities, urls


def test_shared_code_keeps_both_rows_and_reorders_without_changes(shared):
    api, localities, urls = shared
    first = query(api, QUESTION)
    assert first.status == "complete" and len(first.rows) == 2
    assert {r.fields["name"].value for r in first.rows} == {"Vilvoorde Peutie", "Vilvoorde"}
    assert len({r.key for r in first.rows}) == 2
    assert all(r.fields["identifiers"].value["postal_code"] == "1800" for r in first.rows)
    assert len(list(csv.DictReader(io.StringIO("".join(csv_lines(first)))))) == 2
    localities.reverse()
    second = query(api, QUESTION, fresh=True, previous=first.snapshot.model_dump())
    assert len(urls) == 2 and first.snapshot == second.snapshot
    assert second.changes.unchanged == 2
    localities[0]["latitude"] = "50.931"
    corrected = query(api, QUESTION, fresh=True, previous=first.snapshot.model_dump())
    assert corrected.changes.changed == [first.rows[1].key]
    assert corrected.changes.unchanged == 1


@pytest.mark.parametrize("size", [1, 10])
def test_weather_for_shared_code_does_not_pick_arbitrary_locality(shared, size):
    client, _, urls = shared
    report = query(client, WEATHER, limit=size)
    assert report.status == "partial"
    assert len(report.rows) == min(2, size)
    assert all(row.fields["name"].confidence == "candidate" for row in report.rows)
    assert any("localities" in note for note in report.coverage.limitations)
    assert urls == ["https://api.zippopotam.us/be/1800"]


@pytest.mark.skipif(os.getenv("PERGAMON_LIVE_POSTAL") != "1", reason="reads real postal data")
def test_postal_lookups_across_countries():
    with TestClient(create_app(Settings(enable_ask=True, redis_url=None))) as client:
        for country, code, places in (
            ("Switzerland", "1700", {"Fribourg"}),
            ("Belgium", "1800", {"Vilvoorde", "Vilvoorde Peutie"}),
            ("Australia", "2000", {"Sydney", "The Rocks", "Haymarket"}),
        ):
            report = query(client, f"Which town is served by postcode {code} in {country}?")
            assert report.status == "complete"
            assert places <= {r.fields["name"].value for r in report.rows}
            assert (
                len(report.rows) == len(report.snapshot.entries) == report.sources[0].page_records
            )
            assert report.sources[0].provenance.upstream_status == 200
            assert not report.sources[0].provenance.cache_hit
