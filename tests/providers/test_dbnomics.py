from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intents.finance import interpret

QUESTION = "What was the U.S. unemployment rate in July 2020?"
SITE = "api.db.nomics.world"
LIMIT_MESSAGE = (
    "Request could not be serviced, as the daily threshold for requests has been reached."
)


def archive(**values):
    return {
        "series": {
            "num_found": 1,
            "docs": [
                {
                    "provider_code": "BLS",
                    "dataset_code": "ln",
                    "series_code": "LNS14000000",
                    "@frequency": "monthly",
                    "indexed_at": "2021-01-01T00:00:00Z",
                    "dimensions": {"seasonal": "S"},
                    "period": ["2020-06", "2020-07", "2020-08"],
                    "period_start_day": ["2020-06-01", "2020-07-01", "2020-08-01"],
                    "value": [11.0, 10.2, 8.4],
                    **values,
                }
            ],
        }
    }


def test_daily_threshold_is_not_a_retry_and_archive_preserves_original_failure(settings):
    requests = []
    settings.enable_ask = True

    def serve(req):
        requests.append(req.url.host)
        if req.url.host == "api.bls.gov":
            return httpx.Response(
                200,
                json={"status": "REQUEST_NOT_PROCESSED", "message": [LIMIT_MESSAGE], "Results": {}},
            )
        assert req.url.host == SITE
        assert req.url.path == "/v22/series/BLS/ln/LNS14000000"
        assert req.url.params["observations"] == "1"
        return httpx.Response(200, json=archive())

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(serve), resolve_dns=False)
    ) as client:
        result = client.post("/v1/ask", json={"question": QUESTION}).raise_for_status().json()
        primary, historical = result["sources"]
        assert requests == ["api.bls.gov", SITE]
        assert primary["error"]["code"] == "upstream_rate_limited"
        assert primary["error"]["retryable"] is False
        assert historical["provenance"]["source_urls"][0].startswith("https://" + SITE)
        (row,) = result["rows"]
        assert row["fields"]["value"]["value"] == 10.2
        assert row["fields"]["value"]["source"] == 1
        assert row["fields"]["dimensions"]["value"]["series_through"] == "2020-08"
        assert any("archive indexed" in note for note in result["coverage"]["limitations"])
        assert any("daily" in note for note in result["coverage"]["limitations"])
        bounded = (
            client.post("/v1/ask", json={"question": QUESTION, "max_calls": 1, "fresh": True})
            .raise_for_status()
            .json()
        )
        assert bounded["status"] == "failed" and not bounded["rows"]
        assert requests == ["api.bls.gov", SITE, "api.bls.gov"]


@pytest.mark.parametrize(
    "patch",
    [
        {"series_code": "CUUR0000SA0"},
        {"dimensions": {"seasonal": "U"}},
        {"value": [11]},
        {"period": ["2020-07", "2020-07", "2020-08"]},
        {"period_start_day": ["2020-06-01", "2020-08-01", "2020-09-01"]},
        {"value": [11.0, "NA", 8.4]},
        {"value": [11, False, 8.4]},
        {"provider_code": "Other"},
        {"@frequency": "annual"},
    ],
)
def test_wrong_series_and_missing_values_are_never_replaced_by_a_nearby_month(settings, patch):
    def serve(req):
        assert req.url.host == SITE
        return httpx.Response(200, json=archive(**patch))

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(serve), resolve_dns=False)
    ) as client:
        data = (
            client.post(
                "/v1/records",
                json={
                    "calls": [
                        {
                            "provider": "dbnomics",
                            "capability": "observations.get",
                            "options": {"series_id": "LNS14000000", "month": "2020-07"},
                        }
                    ]
                },
            )
            .raise_for_status()
            .json()
        )
        assert data["status"] == "failed" and data["record_count"] == 0


@pytest.mark.parametrize(
    "question",
    [
        "What is the latest US unemployment rate?",
        "What did the BLS publish for US unemployment in December 2020?",
        "US CPI from 2001 to 2011",
        "Show me US nonfarm payrolls for November 2019.",
    ],
)
def test_archive_is_not_substituted_for_the_latest_release_or_a_different_series(question):
    route = interpret(question)
    assert route is not None
    assert not route.alternatives
