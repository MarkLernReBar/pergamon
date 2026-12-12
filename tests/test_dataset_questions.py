from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intent import interpret
from pergamon.questions import Report


@pytest.mark.parametrize(
    ("q", "expected", "term"),
    [
        (
            "Which open data does the city of calgary publish about business permits?",
            "portal-data-calgary-ca",
            "business permits",
        ),
        ("Search New York State open data for libraries", "portal-data-ny-gov", "libraries"),
        (
            "Which air quality datasets does the city of Paris publish?",
            "portal-opendata-paris-fr",
            "air quality",
        ),
        (
            "Find council housing datasets on Camden UK open data",
            "portal-opendata-camden-gov-uk",
            "council housing",
        ),
        ("Find datasets about open space in Paris", "portal-opendata-paris-fr", "open space"),
        (
            "Read three rows from the Boston open data dataset about apricots",
            "portal-data-boston-gov",
            "apricots",
        ),
    ],
)
def test_publisher_and_topic_have_separate_boundaries(q, expected, term):
    route = interpret(q)
    assert route and route.calls[0].provider == expected
    assert route.calls[0].options["query"] == term


@pytest.mark.parametrize(
    "q",
    [
        "Does Camden council publish any open data about housing?",
        "Show me the New York City and Boston open data portals about parking.",
        "Read some public data rows from a dataset in the ACT Government open data portal.",
    ],
)
def test_multiple_or_insufficient_publisher_references_cannot_issue_a_request(settings, q):
    report = _ask(settings, q, pytest.fail)
    assert report.status == "clarify" and not report.calls and not report.sources


def _ask(settings, q, handle, **kwargs):
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as client:
        response = client.post("/v1/ask", json={"question": q, **kwargs})
        return Report.model_validate(response.raise_for_status().json())


def _dataset(key, title):
    return {
        "resource": {"id": key, "name": title},
        "permalink": "https://data.cityofnewyork.us/d/" + key,
    }


def test_search_inspects_the_next_page_before_presenting_a_weak_match(settings):
    offsets = []

    def publisher(request):
        assert request.url.path == "/api/catalog/v1"
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        results = (
            [_dataset(f"id0{i}-9999", f"Park events {i}") for i in range(5)]
            if not offset
            else [_dataset("abcd-1234", "Public bicycle stands")]
        )
        return httpx.Response(200, json={"resultSetSize": 6, "results": results})

    report = _ask(settings, "Search NYC open data for bicycle stands", publisher)
    assert offsets == [0, 5]
    assert report.status == "complete" and len(report.rows) == 1
    assert report.rows[0].fields["title"].source == 1
    assert report.rows[0].fields["title"].value == "Public bicycle stands"
    assert report.sources[0].records[0].title == "Park events 0"


@pytest.mark.parametrize("read", [False, True])
def test_row_reader_requires_the_unique_subject_of_an_explicit_row_request(settings, read):
    def publisher(request):
        if request.url.path == "/resource/abcd-1234.json":
            assert read and int(request.url.params["$limit"]) == 2
            return httpx.Response(200, json=[{"stand": 10}, {"stand": 11}])
        assert request.url.params["q"] == "Bicycle Stands"
        return httpx.Response(
            200,
            json={
                "resultSetSize": 2,
                "results": [
                    _dataset("test-9999", "Bicycle Stands Before 2010"),
                    _dataset("abcd-1234", "Bicycle Stands"),
                ],
            },
        )

    verb = "Read the first two rows of" if read else "Find datasets on"
    report = _ask(settings, verb + " Bicycle Stands on NYC open data", publisher)
    assert report.status == "complete" and len(report.rows) == 2
    if read:
        assert [r.fields["columns"].value for r in report.rows] == [{"stand": 10}, {"stand": 11}]
        assert all(r.fields["identifiers"].value["dataset_id"] == "abcd-1234" for r in report.rows)
        assert report.sources[-1].call.options["dataset_id"] == "abcd-1234"
    else:
        assert len(report.sources) == 1 and all(
            r.fields["kind"].value == "dataset" for r in report.rows
        )


def test_cannot_take_a_different_row_dataset_by_default(settings):
    def publisher(request):
        assert request.url.path == "/api/catalog/v1"
        return httpx.Response(
            200,
            json={
                "resultSetSize": 2,
                "results": [
                    _dataset("test-9999", "Bicycle Stands Before 2010"),
                    _dataset("abcd-1234", "Bicycle Stands Since 2010"),
                ],
            },
        )

    report = _ask(settings, "Read rows of Bicycle Stands on NYC open data", publisher)
    assert report.status == "partial"
    assert all(r.fields["title"].confidence == "candidate" for r in report.rows)
    assert len(report.rows) == 2 and len(report.sources) == 1


@pytest.mark.parametrize(("conflict", "budget"), [(False, 5), (True, 5), (False, 2)])
def test_local_keyword_requires_published_labels_and_a_budget(settings, conflict, budget):
    calls = []

    def publisher(req):
        args = req.url.params
        calls.append(req.url.host)
        if req.url.host == "www.wikidata.org":
            if args["action"] == "wbsearchentities":
                return httpx.Response(
                    200,
                    json={
                        "searchinfo": {},
                        "search": [
                            {"id": "Q1", "label": "gardens"},
                            {"id": "Q2", "label": "Gardens"},
                        ],
                    },
                )
            assert args["languages"] == "fr"
            key = args["ids"]
            value = "parcs" if conflict and key == "Q2" else "jardins"
            return httpx.Response(
                200,
                json={
                    "entities": {
                        key: {"id": key, "labels": {"fr": {"language": "fr", "value": value}}}
                    }
                },
            )
        assert req.url.host == "opendata.paris.fr"
        if "gardens" in args["where"]:
            return httpx.Response(200, json={"total_count": 0, "results": []})
        assert not conflict and "jardins" in args["where"]
        return httpx.Response(
            200,
            json={
                "total_count": 1,
                "results": [
                    {
                        "dataset_id": "jardins",
                        "metas": {"default": {"title": "Jardins de la ville"}},
                    }
                ],
            },
        )

    report = _ask(settings, "Find datasets about gardens in Paris", publisher, max_calls=budget)
    assert len(calls) <= budget and report.sources[0].status == "empty"
    if conflict or budget < 5:
        assert report.status == "empty" and not report.rows
        assert calls.count("opendata.paris.fr") == 1
        reason = "No unique local label" if conflict else "Too few calls remain"
        assert any(reason in note for note in report.coverage.limitations)
    else:
        assert report.status == "complete" and report.rows[0].fields["title"].source == 4
        assert report.sources[4].call.options["query"] == "jardins"
        assert all(s.provenance and s.provenance.source_urls for s in report.sources)


@pytest.mark.parametrize(
    "tail",
    [
        "and deliver a deduplicated dataset with supporting evidence.",
        "as a CSV dataset.",
        "and export them as a single dataset.",
    ],
)
def test_output_dataset_does_not_redirect_a_cohort_lookup(tail):
    cohort = interpret("Find active commercial HVAC contractors in Chicago " + tail)
    assert cohort and cohort.kind == "contractors" and cohort.calls[0].provider == "socrata"
    catalog = interpret("Find datasets about open space in Paris " + tail)
    assert catalog and catalog.calls[0].provider == "portal-opendata-paris-fr"
    assert catalog.calls[0].options["query"] == "open space"
