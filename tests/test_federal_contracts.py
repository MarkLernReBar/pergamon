"""Federal prime-award corroboration added to, not substituted for, City evidence."""

import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.app import create_app
from pergamon.federal import _queries, _street, requested
from pergamon.intents.contractors import ACTIVITIES, CURRENT, HISTORY, LicenseCohort, interpret
from pergamon.providers.government import USAspendingAdapter, USAspendingSearchOptions

TASK = (
    "Find active commercial HVAC contractors in Chicago, identify the legal operators, "
    "determine which have received government contracts, check which are hiring, and "
    "deliver a deduplicated dataset with supporting evidence."
)
LOCAL_TASK = "List Chicago's active commercial HVAC businesses and their open jobs."


def _license(account, name, street, zip_code):
    plan = interpret(TASK)
    assert isinstance(plan, LicenseCohort)
    return {
        "id": f"{account}-1",
        "account_number": account,
        "site_number": "1",
        "license_id": f"{account}-1",
        "license_number": "1",
        "legal_name": name,
        "address": street,
        "city": "CHICAGO",
        "state": "IL",
        "zip_code": zip_code,
        "business_activity": ACTIVITIES["902"],
        "business_activity_id": "902",
        "license_status": "AAI",
        "license_start_date": plan.as_of.isoformat(),
        "expiration_date": (plan.as_of + timedelta(days=4)).isoformat(),
    }


HEATING = {
    "vendor_id": "V-COMM",
    "vendor_name": "COMMERCIAL HEATING & AIR CONDITIONING LLC",
    "address_1": "2344 W HUBBARD ST 1 1",
    "city": "CHICAGO",
    "state": "IL",
    "zip": "60612",
}
CORE = {
    "vendor_id": "V-CORE",
    "vendor_name": "CORE MECHANICAL HEATING LLC",
    "address_1": "4632-4634 W LAWRENCE AVE",
    "city": "CHICAGO",
    "state": "IL",
    "zip": "60630",
}
AWARDS = {
    "commercial-1-C": {
        "piid": "VA257-11-C-0001",
        "generated_internal_id": "commercial-1-C",
        "Recipient Name": "COMMERCIAL HEATING & AIR CONDITIONING LLC",
        "recipient": {
            "recipient_name": "COMMERCIAL HEATING & AIR CONDITIONING LLC",
            "recipient_uei": "YSN7VWAC89M1",
            "location": {
                "address_line1": "2344 W HUBBARD ST",
                "city_name": "CHICAGO",
                "state_code": "IL",
                "zip5": "60612",
                "location_country_code": "USA",
            },
        },
        "period_of_performance": {"start_date": "2011-03-01", "end_date": "2011-09-30"},
        "awarding_agency": {"toptier_agency": {"name": "Department of Veterans Affairs"}},
        "total_obligation": 61000.0,
    },
    "core-1-C": {
        "piid": "GS07P-10-C-0002",
        "generated_internal_id": "core-1-C",
        "Recipient Name": "CORE MECHANICAL HEATING INC",
        "recipient": {
            "recipient_name": "CORE MECHANICAL HEATING INC",
            "recipient_uei": "D89LEE6THDG1",
            "location": {
                "address_line1": "4632 W LAWRENCE AVE",
                "city_name": "CHICAGO",
                "state_code": "IL",
                "zip5": "60630",
                "location_country_code": "USA",
            },
        },
        "period_of_performance": {"start_date": "2010-02-01", "end_date": "2010-11-30"},
        "awarding_agency": {"toptier_agency": {"name": "General Services Administration"}},
        "total_obligation": 24000.0,
    },
}
VENDORS = {HEATING["vendor_id"]: HEATING, CORE["vendor_id"]: CORE}
AWARD_IDS = {HEATING["vendor_id"]: "ABC210", CORE["vendor_id"]: "CORE100"}


@pytest.fixture
def federal_survey(settings):
    settings.enable_ask = True
    licenses = [
        _license(
            "118", "Commercial Heating & Air Conditioning LLC", "2344 W HUBBARD ST 1 1", "60612"
        ),
        _license("220", "Core Mechanical Heating, LLC", "4632-4634 W LAWRENCE AVE 1ST", "60630"),
    ]
    hosts = []

    def respond(req):
        hosts.append(req.url.host)
        query = req.url.params
        if req.url.host == "data.cityofchicago.org":
            if CURRENT in req.url.path:
                return httpx.Response(404)
            if HISTORY in req.url.path:
                if "count(" in query["$select"]:
                    return httpx.Response(200, json=[{"licenses": "2", "operators": "2"}])
                return httpx.Response(200, json=licenses)
            if "distinct " in query["$select"]:
                return httpx.Response(200, json=[HEATING, CORE])
            for vendor_id, vendor in VENDORS.items():
                if f"vendor_id='{vendor_id}'" in query["$where"]:
                    return httpx.Response(
                        200,
                        json=[
                            {
                                **vendor,
                                "id": vendor_id,
                                "approval_date": "2024-03-01",
                                "purchase_order_contract_number": AWARD_IDS[vendor_id],
                            }
                        ],
                    )
            raise AssertionError("Unexpected City query: " + repr(query))
        assert req.url.host == "api.usaspending.gov"
        if req.url.path.endswith("/search/spending_by_award/"):
            body = json.loads(req.content)
            assert body["filters"]["recipient_search_text"] == ["HEATING"]
            assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]
            assert body["filters"]["recipient_locations"] == [
                {"country": "USA", "state": "IL", "city": "CHICAGO"}
            ]
            assert body["sort"] == "Award Amount" and body["order"] == "asc" and body["limit"] == 20
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "Award ID": award["piid"],
                            "Recipient Name": award["Recipient Name"],
                            "Award Amount": award["total_obligation"],
                            "generated_internal_id": award["generated_internal_id"],
                        }
                        for award in AWARDS.values()
                    ],
                    "page_metadata": {"total": 2, "hasNext": False},
                },
            )
        award_id = req.url.path.rstrip("/").rsplit("/", 1)[-1]
        return httpx.Response(200, json=AWARDS[award_id])

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        yield api, hosts, licenses


def test_award_search_takes_typed_recipient_and_geography_filters(settings):
    body = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body.update(json.loads(request.content))
        return httpx.Response(
            200, json={"results": [], "page_metadata": {"total": 0, "hasNext": False}}
        )

    from pergamon.http import HttpGateway

    async def run() -> None:
        http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        try:
            await USAspendingAdapter(http).execute(
                "awards.search",
                USAspendingSearchOptions(
                    recipient_search_text=["COMMERCIAL HEATING"],
                    locations=[{"country": "USA", "state": "IL", "city": "CHICAGO"}],
                    start_date="2008-10-01",
                    order="asc",
                    limit=20,
                ),
                request_id="test",
            )
        finally:
            await http.close()

    import asyncio

    asyncio.run(run())
    assert body["filters"]["recipient_search_text"][0] == "COMMERCIAL HEATING"
    assert "keywords" not in body["filters"]
    assert body["filters"]["recipient_locations"] == [
        {"country": "USA", "state": "IL", "city": "CHICAGO"}
    ]
    assert body["sort"] == "Award Amount" and body["order"] == "asc"
    assert body["filters"]["time_period"] == [
        {"start_date": "2008-10-01", "end_date": body["filters"]["time_period"][0]["end_date"]}
    ]


def test_award_search_requires_one_criterion():
    with pytest.raises(ValidationError):
        USAspendingSearchOptions(limit=5)
    with pytest.raises(ValidationError):
        USAspendingSearchOptions(recipient_search_text=["  "])


def test_federal_award_is_added_and_never_joins_a_conflicting_suffix(federal_survey):
    api, hosts, _ = federal_survey
    report = api.post("/v1/ask", json={"question": TASK}).json()
    assert "api.usaspending.gov" in hosts
    assert report["status"] == "partial"
    heating, core = report["rows"]

    # The municipal award is untouched; the federal award is a separate field.
    assert heating["fields"]["government_contract"]["value"] == "ABC210"
    assert heating["links"]["government_contract"]["status"] == "match"
    assert heating["fields"]["federal_award"]["value"] == "VA257-11-C-0001"
    assert heating["fields"]["federal_award"]["confidence"] == "corroborated"
    assert heating["links"]["federal_award"]["status"] == "match"
    assert heating["fields"]["federal_recipient_uei"]["value"] == "YSN7VWAC89M1"

    cell = heating["fields"]["federal_recipient_location"]
    records = report["sources"][cell["source"]]["records"]
    (record,) = [item for item in records if item["id"] == cell["record_id"]]
    assert record["kind"] == "award"
    assert record["facts"]["recipient_location"].startswith("2344 W HUBBARD ST, CHICAGO")
    assert report["sources"][cell["source"]]["provenance"]["source_urls"]

    # Same street and city, but LLC against INC is not the same legal entity.
    assert "federal_award" not in core["fields"]
    assert "federal_award" not in core["links"]
    assert "legal forms" in core["gaps"]["federal_award"]
    assert core["fields"]["government_contract"]["value"] == "CORE100"

    step = report["coverage"]["investigations"]["federal_awards"]
    assert (step["considered"], step["checked"], step["verified"]) == (2, 2, 1)
    assert any(
        "not complete federal coverage" in text for text in report["coverage"]["limitations"]
    )


def test_local_only_question_does_not_search_federal_awards(settings):
    settings.enable_ask = True
    plan = interpret(LOCAL_TASK)
    assert isinstance(plan, LicenseCohort)
    licenses = [_license("118", "Everblue Heat, Inc.", "81 N ORCHARD ST 1ST", "60603")]
    hosts = []

    def respond(req):
        hosts.append(req.url.host)
        query = req.url.params
        if CURRENT in req.url.path:
            return httpx.Response(404)
        if "count(" in query["$select"]:
            return httpx.Response(200, json=[{"licenses": "1", "operators": "1"}])
        return httpx.Response(200, json=licenses)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        report = api.post("/v1/ask", json={"question": LOCAL_TASK}).json()
    assert set(hosts) == {"data.cityofchicago.org"}
    assert "federal_awards" not in report["coverage"]["investigations"]
    assert all("federal_award" not in row["fields"] for row in report["rows"])


def test_chicago_floor_and_unit_tail_is_not_part_of_the_street():
    assert _street("2344 W HUBBARD ST 1 1") == "2344 W HUBBARD ST"
    assert _street("4632-4634 W LAWRENCE AVE 1ST") == "4632-4634 W LAWRENCE AVE"
    # A following direction is a street component, never a unit.
    assert _street("100 MAIN ST N") == "100 MAIN ST N"
    assert requested("which have received government contracts")
    assert not requested("active commercial HVAC contractors in Chicago")


def test_query_tokens_come_from_names_shared_by_several_operators():
    queries = _queries(
        [
            "EVERBLUE HEATING INC",
            "NORTHSIDE HEATING LLC",
            "WEST LOOP HEATING CORP",
        ]
    )
    assert [query.token for query in queries] == ["HEATING"]
    assert queries[0].operators == [0, 1, 2]
    assert _queries(["ONE COOLING INC", "TWO COOLING LLC"])[0].token == "COOLING"
    # A token used by a single operator cannot pay for a query page.
    assert _queries(["EVERBLUE HEATING INC", "SOMEONE ELSE LLC"]) == []


def test_crowded_budget_keeps_a_call_for_employers_and_says_so(federal_survey):
    api, _, _ = federal_survey
    report = api.post("/v1/ask", json={"question": TASK, "max_calls": 5}).json()
    heating, _ = report["rows"]
    assert "government_contract" not in heating["fields"]
    assert "employer pages" in heating["gaps"]["government_contract"]
    assert any("employer pages" in text for text in report["coverage"]["limitations"])
    assert len(report["sources"]) == 5
    # The federal search ran on the last call, so no detail lookup could follow it.
    assert "federal_award" not in heating["fields"]
    assert any("detail lookup" in text for text in report["coverage"]["limitations"])
