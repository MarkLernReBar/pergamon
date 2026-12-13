from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.contracts import ErrorDetail
from pergamon.errors import UpstreamRateLimited
from pergamon.mcp_server import _error

DOI = "10.1038/nature12373"
CALL = {"provider": "crossref", "capability": "works.get", "options": {"doi": DOI}}


def test_unknown_options_fail_before_fetch_on_all_routes(settings):
    def no_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(request.url)

    call = {**CALL, "options": {**CALL["options"], "limti": 1}}
    app = create_app(settings, http_transport=httpx.MockTransport(no_request), resolve_dns=False)
    with TestClient(app) as api:
        full = api.post("/v1/scrape", json=call)
        assert full.status_code == 422
        batch = api.post("/v1/batch", json={"calls": [call]}).json()
        assert batch["items"][0]["error"] == full.json()["error"]
        for preview in (False, True):
            res = api.post("/v1/records", json={"calls": [call], "preview": preview}).json()
            assert res["status"] == "failed"
            assert res["sources"][0]["error"]["details"] == full.json()["error"]["details"]
            assert res["sources"][0]["error"]["details"]["unknown"] == ["limti"]


def test_shorter_requested_freshness_rechecks_long_lived_cache(settings):
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"message": {"DOI": DOI, "title": [f"Version {calls}"]}})

    app = create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    with TestClient(app) as api:
        original = api.post("/v1/scrape", json=CALL).json()
        assert original["primitives"][0]["title"] == "Version 1"
        cache = app.state.cache
        key = app.state.gateway._cache_key("crossref", "works.get", CALL["options"])
        original["provenance"]["fetched_at"] = (
            datetime.now(UTC) - timedelta(seconds=45)
        ).isoformat()
        api.portal.call(cache.set, key, original, 60)
        assert api.post("/v1/scrape", json=CALL).json()["provenance"]["cache_hit"]
        explicit = {**CALL, "cache_ttl_seconds": 10}
        res = api.post("/v1/records", json={"calls": [explicit]}).json()["sources"][0]
        assert not res["provenance"]["cache_hit"]
        assert res["records"][0]["title"] == "Version 2"
        assert api.post("/v1/scrape", json=explicit).json()["provenance"]["cache_hit"]
        assert calls == 2


def test_retry_after_is_preserved_in_errors_and_successful_siblings(settings):
    def throttled(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "600"})

    app = create_app(settings, http_transport=httpx.MockTransport(throttled), resolve_dns=False)
    with TestClient(app) as api:
        full = api.post("/v1/scrape", json=CALL)
        assert full.status_code == 429
        assert int(full.headers["Retry-After"]) == full.json()["error"]["retry_after_seconds"]
        body = {"calls": [CALL, {"provider": "feeds", "capability": "feeds.list"}]}
        records = api.post("/v1/records", json=body).json()
        assert records["status"] == "partial" and records["sources"][1]["records"]
        assert records["sources"][0]["error"]["retry_after_seconds"] > 0
        assert [c["provider"] for c in records["retry_calls"]] == ["crossref"]
        batch = api.post("/v1/batch", json=body).json()["items"]
        assert batch[0]["error"]["retry_after_seconds"] > 0 and batch[1]["success"]
    error = UpstreamRateLimited("wait", retry_after=60, upstream_status=429)
    assert _error(error)["error"] == ErrorDetail.from_exception(error).model_dump()
    assert _error(error)["error"]["retry_after_seconds"] == 60


def test_primitive_mappings_and_planning_repair(settings):
    with TestClient(create_app(settings)) as api:
        coverage = api.get("/v1/primitives/coverage").json()
        registered = api.get("/v1/providers").json()["providers"]
        assert not any(coverage["generic"].values())
        assert {p["id"]: set(p["capabilities"]) for p in registered} == {
            k: set(v) for k, v in coverage["typed"].items()
        }
        plan = api.post("/v1/plan", json={"task": "business-licenses:businesses.search"}).json()
        schema = plan["candidates"][0]["input_schema"]
        assert "chicago" in schema["properties"]["site"]["enum"]
        assert schema["additionalProperties"] is False
        for phrase in ("New York City", "city of New York", "NYC"):
            task = {"task": f"public datasets {phrase}", "inputs": {"query": "parks"}}
            plan = api.post("/v1/plan", json=task).json()
            assert plan["calls"][0]["provider"] == "portal-data-cityofnewyork-us"


def test_access_denied_cannot_create_a_retry_call(settings):
    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    app = create_app(settings, http_transport=httpx.MockTransport(denied), resolve_dns=False)
    with TestClient(app) as api:
        evidence = api.post("/v1/records", json={"calls": [CALL]}).json()
        assert evidence["status"] == "failed"
        assert not evidence["retry_calls"]
        error = evidence["sources"][0]["error"]
        assert error["upstream_status"] == 403 and not error["retryable"]


def test_exact_doi_before_compact_limit(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["query"] == f'DOI:"{DOI}"'
        return httpx.Response(
            200,
            json={
                "hitCount": 2,
                "resultList": {
                    "result": [
                        {"id": "21", "source": "MED", "doi": "10.1000/unrelated", "title": "A"},
                        {"id": "22", "source": "MED", "doi": DOI, "title": "B"},
                    ]
                },
            },
        )

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as api:
        data = api.post(
            "/v1/records",
            json={
                "limit": 1,
                "calls": [
                    {
                        "provider": "europepmc",
                        "capability": "articles.search",
                        "require_doi": DOI,
                        "options": {"query": f'DOI:"{DOI}"', "limit": 2},
                    }
                ],
            },
        ).json()
        src = data["sources"][0]
        assert src["excluded"] == 1 and src["records"][0]["title"] == "B"
        assert not data["next_calls"]
        prepared = api.post(
            "/v1/research",
            json={
                "topic": "papers",
                "query": DOI,
                "providers": ["europepmc"],
                "preview": True,
            },
        ).json()
        assert prepared["sources"][0]["call"]["options"]["query"] == f'DOI:"{DOI}"'
        assert prepared["sources"][0]["call"]["options"]["result_type"] == "lite"


def test_museum_reference_and_feed_timestamp(settings):
    def feed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"""
        <rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
          <item><title>Report</title><dc:date>2026-12-09T09:47:11+00:00</dc:date></item>
        </channel></rss>""",
        )

    app = create_app(settings, http_transport=httpx.MockTransport(feed), resolve_dns=False)
    with TestClient(app) as api:
        for value in (
            "artic:16568",
            "https://www.artic.edu/artworks/16568/water-lilies",
            "Art Institute of Chicago artwork object 16568",
        ):
            response = api.post("/v1/plan", json={"task": value}).json()
            assert response["calls"] == [
                {
                    "provider": "artic",
                    "capability": "artworks.get",
                    "options": {"artwork_id": 16568},
                    "start": 0,
                }
            ]
        data = api.post(
            "/v1/records",
            json={
                "calls": [
                    {
                        "provider": "feeds",
                        "capability": "feed.read",
                        "options": {"feed": "bank-of-canada"},
                    }
                ]
            },
        ).json()
        assert data["sources"][0]["records"][0]["facts"]["published_at"] == "2026-12-09T09:47:11Z"


def test_explicit_source_deadline_wins(settings):
    from pergamon.config import Settings

    defaults = Settings.model_construct()
    assert defaults.timeout_for("europepmc") == 35
    assert defaults.timeout_for("crossref") == 20
    assert defaults.timeout_for("swiss-transport") == 35
    assert settings.timeout_for("swiss-transport") == settings.request_timeout_seconds
    assert settings.timeout_for("europepmc") == settings.request_timeout_seconds


def test_slow_dataverse_search_honors_the_operator_timeout(settings):
    from pergamon.config import Settings

    def search(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "datasets.up.edu.pe"
        seen.append(request.extensions["timeout"]["read"])
        item = {
            "name": "University survey", "type": "dataset",
            "global_id": "doi:10.1234/survey", "url": "https://doi.org/10.1234/survey",
        }
        return httpx.Response(200, json={"status": "OK", "data": {
            "total_count": 1, "items": [item],
        }})

    seen: list[float] = []
    query = {
        "provider": "portal-datasets-up-edu-pe", "capability": "datasets.search",
        "options": {"limit": 2},
    }
    defaults = Settings.model_construct()
    assert defaults.timeout_for("portal-data-brin-go-id") == defaults.request_timeout_seconds
    for config in (defaults, settings):
        with TestClient(
            create_app(config, http_transport=httpx.MockTransport(search), resolve_dns=False)
        ) as api:
            result = api.post("/v1/records", json={"calls": [query]}).raise_for_status().json()
            assert result["status"] == "complete" and result["record_count"] == 1
            assert seen[-1] == config.timeout_for(query["provider"])
    assert seen == [110.0, settings.request_timeout_seconds]


def test_personal_wording_is_not_an_automatic_abstention(settings):
    with TestClient(create_app(settings)) as api:
        registry = api.app.state.registry
        assert registry.search_capabilities("weather forecast for my city")
        assert not registry.search_capabilities("translate my contract into French")
        assert not registry.search_capabilities("draft an article about company earnings")


def test_station_read_uses_source_timeout_and_reuses_the_exact_result():
    from pergamon.config import Settings

    settings = Settings.model_construct(enable_ask=True)
    seen = []

    def station(request):
        seen.append((request.url.params["query"], request.extensions["timeout"]["read"]))
        return httpx.Response(200, json={"stations": [{
            "id": "8507000", "name": "Bern", "coordinate": {"x": 46.949, "y": 7.439}
        }]})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(station), resolve_dns=False)
    ) as api:
        query = {"question": "Give the UIC station code for Bern and the latitude recorded for it."}
        first = api.post("/v1/ask", json=query).raise_for_status().json()
        again = api.post("/v1/ask", json=query).raise_for_status().json()
    assert first["status"] == "complete" and first["rows"] == again["rows"]
    assert again["sources"][0]["provenance"]["cache_hit"]
    assert seen == [("Bern", 35.0)]
