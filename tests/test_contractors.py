import csv
import io
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intents.contractors import (
    ACTIVITIES,
    CURRENT,
    HISTORY,
    LicenseCohort,
    interpret,
)

TASK = "List Chicago's active commercial HVAC businesses with government contracts and jobs."


def _license(account, site, name, street="81 N ORCHARD ST 1ST"):
    plan = interpret(TASK)
    assert isinstance(plan, LicenseCohort)
    return {
        "id": f"{account}-{site}",
        "account_number": account,
        "site_number": site,
        "license_id": f"{account}-{site}",
        "license_number": site,
        "legal_name": name,
        "address": street,
        "city": "CHICAGO",
        "state": "IL",
        "zip_code": "60603",
        "business_activity": ACTIVITIES["902"],
        "business_activity_id": "902",
        "license_status": "AAI",
        "license_start_date": plan.as_of.isoformat(),
        "expiration_date": (plan.as_of + timedelta(days=4)).isoformat(),
    }


@pytest.fixture
def survey(settings):
    settings.enable_ask = True
    licenses = [
        _license("118", "1", "Everblue Heat, Inc."),
        _license("118", "2", "Everblue Heat, Inc.", "99 TEST ROAD"),
        _license("220", "3", "Everblue Heat LLC"),
    ]
    vendors = [
        {
            "vendor_id": "22X",
            "vendor_name": "EVERBLUE HEAT INC",
            "address_1": "81 N ORCHARD ST",
            "city": "CHICAGO",
            "state": "IL",
            "zip": "60603",
        }
    ]
    calls = []

    def respond(req):
        assert req.url.host == "data.cityofchicago.org"
        calls.append(req.url)
        query = req.url.params
        if CURRENT in req.url.path:
            return httpx.Response(404)
        if HISTORY in req.url.path:
            assert "license_start_date <=" in query["$where"]
            if "count(" in query["$select"]:
                return httpx.Response(200, json=[{"licenses": "3", "operators": "2"}])
            return httpx.Response(200, json=licenses)
        if "distinct " in query["$select"]:
            assert "EVERBLUE%HEAT%" in query["$where"]
            return httpx.Response(200, json=vendors)
        assert "vendor_id='22X'" in query["$where"]
        return httpx.Response(
            200,
            json=[
                {
                    **vendors[0],
                    "id": "abc",
                    "approval_date": "2024-03-01",
                    "purchase_order_contract_number": "ABC210",
                }
            ],
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        yield api, licenses, vendors, calls


def test_verified_order_and_distinct_operators_with_same_trade_name(survey):
    api, _, _, calls = survey
    preview = api.post("/v1/ask", json={"question": TASK, "preview": True}).json()
    assert not calls and preview["status"] == "preview"
    assert preview["alternatives"][0]["options"]["dataset_id"] == HISTORY
    report = api.post("/v1/ask", json={"question": TASK}).json()
    assert report["sources"][0]["status"] == "error"
    assert len(calls) == 5 and report["coverage"]["total"] == 2
    assert report["coverage"]["exhaustive"] and report["status"] == "partial"
    a, b = report["rows"]
    assert a["fields"]["license_2_site_number"]["value"] == "2"
    assert a["fields"]["government_contract"]["value"] == "ABC210"
    assert a["links"]["government_contract"]["status"] == "match"
    assert "government_contract" not in b["fields"] and b["gaps"]["government_contract"]
    assert b["links"]["candidate_vendor"]["status"] != "match"
    assert b["fields"]["candidate_vendor_name"]["confidence"] == "candidate"
    assert "hiring" in a["gaps"] and "hiring" in b["gaps"]
    assert report["coverage"]["investigations"]["hiring"]["checked"] == 0
    response = api.post("/v1/ask.csv", json={"question": TASK})
    first, second = list(csv.DictReader(io.StringIO(response.text)))
    assert json.loads(first["identity_links"])["government_contract"]["status"] == "match"
    assert not second["government_contract"]
    assert json.loads(second["missing_evidence"])["government_contract"]


@pytest.mark.parametrize(
    "bad",
    [
        {"business_activity_id": "1902"},
        {"license_status": "REV"},
        {"license_start_date": "2999-01-01"},
        {"expiration_date": "2000-01-01"},
        {"city": "OAK PARK"},
        {"legal_name": ""},
    ],
)
def test_inconsistent_publisher_rows_excluded_and_coverage_limited(survey, bad):
    api, licenses, _, _ = survey
    licenses[-1].update(bad)
    result = api.post("/v1/ask", json={"question": TASK}).json()
    assert result["status"] == "partial" and not result["coverage"]["exhaustive"]
    assert [row["fields"]["account_number"]["value"] for row in result["rows"]] == ["118"]


def test_budget_and_registry_disagreement_cannot_erase_a_gap(survey):
    api, licenses, _, _ = survey
    small = api.post("/v1/ask", json={"question": TASK, "max_calls": 2}).json()
    assert len(small["sources"]) == 2 and small["status"] == "partial"
    assert not small["coverage"]["exhaustive"]
    assert not small["coverage"]["investigations"]["government_contract"]["checked"]
    licenses[1]["legal_name"] = "Other Co."
    result = api.post("/v1/ask", json={"question": TASK, "fresh": True}).json()
    assert len(result["rows"][0]["conflicts"]["legal_name"]) == 2
    assert "government_contract" not in result["rows"][0]["fields"]


def test_require_publisher_origin_before_using_chicago_alias(settings):
    urls = []
    settings.enable_ask = True
    settings.socrata_sites = {"chicago": "https://test.example.org"}
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(urls.append), resolve_dns=False)
    ) as api:
        result = api.post("/v1/ask", json={"question": TASK}).json()
        assert result["status"] == "failed" and not urls
        assert "alias" in result["coverage"]["limitations"][0]
