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
        if req.url.host == "api.usaspending.gov":
            assert req.url.path.endswith("spending_by_award/")
            return httpx.Response(
                200, json={"results": [], "page_metadata": {"total": 0, "hasNext": False}}
            )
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
    assert report["coverage"]["investigations"]["hiring"]["unchecked_keys"] == [a["key"], b["key"]]
    # Five city calls plus one federal search. Both count against the budget.
    assert len(report["sources"]) == 6
    assert report["sources"][-1]["call"]["provider"] == "usaspending"
    assert "2 starting calls" in report["guidance"]
    assert "6 of 20 logical calls" in report["guidance"]
    assert "unobserved" in report["guidance"] and not report["snapshot"]["exhaustive"]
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


@pytest.mark.parametrize(("max_calls", "retries"), [(3, 0), (8, 1)])
def test_city_count_deadline_charges_retry_to_same_budget(survey, monkeypatch, max_calls, retries):
    api, _, _, requests = survey
    gateway = api.app.state.gateway
    execute = gateway.execute_coalesced
    reads = []

    async def delayed(call, *, request_id):
        if "count(" in str(call.options.get("select")) and not reads:
            reads.append(call)
            raise TimeoutError
        return await execute(call, request_id=request_id)

    monkeypatch.setattr(gateway, "execute_coalesced", delayed)
    query = TASK.replace("government", "municipal")
    report = api.post("/v1/ask", json={"question": query, "max_calls": max_calls}).json()
    assert len(report["sources"]) == len(reads) + len(requests) <= max_calls
    assert report["sources"][2]["error"]["code"] == "deadline_exceeded"
    assert report["coverage"]["exhaustive"] == bool(retries)
    if retries:
        assert report["sources"][2]["call"] == report["sources"][3]["call"]
        assert report["sources"][3]["status"] == "ok"
        assert report["rows"][0]["fields"]["government_contract"]["source"] == 5
        assert any("recovered" in s for s in report["coverage"]["limitations"])


@pytest.mark.parametrize("problem", ["other_account", "other_owner", "expired", "wrong_site", None])
def test_employer_second_site_needs_an_in_term_license_on_the_same_account(settings, problem):
    settings.enable_ask = True
    first = _license("809", "2", "D'S AIR & HEATING INC.", "301 N HARBOR AVE 1ST")
    other = _license("809", "1", "D'S AIR & HEATING INC.", "549 N MONTICELLO AVE 1")
    other["zip_code"] = "60624"
    if problem == "other_account":
        other["account_number"] = "810"
    elif problem == "other_owner":
        other["legal_name"] = "D'S AIR & HEATING LLC"
    elif problem == "expired":
        other["expiration_date"] = "2001-01-01"
    elif problem == "wrong_site":
        other["address"] = "809 OTHER ROAD"

    fetched = []

    def fetch(request):
        if request.url.host == "dsairhvac.com":
            fetched.append(request.url.path)
            return httpx.Response(
                200,
                text=(
                    "D's Air &amp; Heating, Inc. 549 N Monticello Ave Chicago IL 60624 "
                    "Open Positions "
                    '<article><h3>Bookkeeper</h3><a href="/contact">Apply Now</a></article>'
                ),
            )
        assert request.url.host == "data.cityofchicago.org"
        if "count(" in request.url.params["$select"]:
            return httpx.Response(200, json=[{"licenses": "1", "operators": "1"}])
        if "account_number='809'" in request.url.params["$where"]:
            return httpx.Response(200, json=[other])
        return httpx.Response(200, json=[first])

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(fetch), resolve_dns=False)
    ) as api:
        result = (
            api.post(
                "/v1/ask",
                json={"question": "Which commercial HVAC contractors in Chicago are hiring?"},
            )
            .raise_for_status()
            .json()
        )
    (row,) = result["rows"]
    if problem:
        assert not fetched and "hiring" in row["gaps"] and "hiring" not in row["fields"]
    else:
        assert fetched == ["/careers"]
        assert row["links"]["hiring"]["status"] == "match"
        assert row["fields"]["office_account_number"]["value"] == "809"
        assert row["fields"]["hiring"]["value"] == "Bookkeeper"
        assert row["fields"]["address"]["value"] != row["fields"]["office_address"]["value"]


@pytest.mark.parametrize("problem", ["misnamed", "branch", "jobs", "street", "zip", None])
def test_trade_name_links_require_the_registered_name_and_a_published_office(settings, problem):
    settings.enable_ask = True
    trade = "Mr. Duct Heating & Air Conditioning"
    license_row = _license("870", "1", "Mr. Duct Inc", "2037 W BELLE PLAINE AVE 1ST")
    license_row["doing_business_as_name"] = "Other operator" if problem == "misnamed" else trade
    license_row["zip_code"] = "60611" if problem == "zip" else "60618"
    pages = []

    def fetch(request):
        if request.url.host == "data.cityofchicago.org":
            if "count(" in request.url.params["$select"]:
                return httpx.Response(200, json=[{"licenses": "1", "operators": "1"}])
            return httpx.Response(200, json=[license_row])
        assert request.url.host == "www.mrductcleaning.com" and request.method == "GET"
        pages.append(request.url.path)
        branch = request.url.path == "/service-areas"
        label = "Another Trading Name" if problem == ("branch" if branch else "jobs") else trade
        schema = json.dumps({"@type": "BreadcrumbList", "name": f"Locations | {label} | IL"})
        page = f"<script type=application/ld+json>{schema}</script>"
        if branch:
            page += ("2039" if problem == "street" else "2037") + (
                " W Belle Plaine Ave.<br>Chicago IL 60618"
            )
        else:
            page += (
                "<h3>Menu</h3>current job openings"
                "<div id=collapsibles><h3>Installer</h3><div>Details</div></div>"
                "<h2>Application for employment</h2><h3>References</h3>"
            )
        return httpx.Response(200, text=page)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(fetch), resolve_dns=False)
    ) as api:
        report = (
            api.post(
                "/v1/ask",
                json={"question": "Which commercial HVAC contractors in Chicago are hiring?"},
            )
            .raise_for_status()
            .json()
        )
    (row,) = report["rows"]
    if problem:
        assert "hiring" in row["gaps"] and "hiring" not in row["fields"]
        assert report["coverage"]["investigations"]["hiring"]["verified"] == 0
    else:
        assert pages == ["/contact/employment-opportunities", "/service-areas"]
        assert row["fields"]["hiring"]["value"] == "Installer"
        assert row["fields"]["registered_trade_name"]["value"] == trade
        assert row["fields"]["employer_office_url"]["value"].endswith("/service-areas")
        assert len(report["sources"][-1]["provenance"]["source_urls"]) == 2
        assert "hiring_2" not in row["fields"]


@pytest.mark.parametrize(
    "change", ["office", "operator", "trade", "stale", "form", "changed", None]
)
def test_employer_statement_needs_the_office_and_registered_alias_but_is_never_a_job(
    settings, change
):
    settings.enable_ask = True
    name = "Ralph's Heating Service, Inc."
    trade = "Ralph's Heating & Air Conditioning"
    license_row = _license("804", "1", name, "2714 E 79TH ST FIRST")
    license_row.update(
        zip_code="60649", doing_business_as_name=trade if change != "trade" else "Other"
    )
    qualifier = "" if change == "changed" else "not "
    statement = f"Ralph's Heating and Air Conditioning is {qualifier}currently hiring."

    def fetch(request):
        assert request.method == "GET"
        if request.url.host == "data.cityofchicago.org":
            if "count(" in request.url.params["$select"]:
                return httpx.Response(200, json=[{"licenses": "1", "operators": "1"}])
            return httpx.Response(200, json=[license_row])
        assert request.url.host == "www.ralphsheating.net"
        if request.url.path == "/contact.php":
            label = name if change != "operator" else "Ralph's Heating Service LLC"
            address = "2711" if change == "office" else "2714"
            page = (
                f"<h1>Contact {label} <small>DBA {trade}</small></h1>"
                f"<p>{address} East 79th Street<br>Chicago, IL 60649</p>"
            )
        else:
            assert request.url.path == "/about/employment.php"
            p = f"<p>{statement} Welcome.</p>"
            if change == "stale":
                p = "<p>Contact us.</p>"
            if change == "form":
                p = f"<form>{p}</form>"
            page = f"<h1>Employment</h1>{p}<script><p>{statement}</p></script>"
        return httpx.Response(200, text=page)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(fetch), resolve_dns=False)
    ) as api:
        report = (
            api.post(
                "/v1/ask",
                json={"question": "Which commercial HVAC contractors in Chicago are hiring?"},
            )
            .raise_for_status()
            .json()
        )
    (row,) = report["rows"]
    check = report["coverage"]["investigations"]["hiring"]
    assert "hiring" not in row["fields"] and "hiring" in row["gaps"]
    assert check["verified"] == 0
    if change in (None, "changed"):
        assert check["checked"] == 1
        assert row["links"]["hiring_notice"]["status"] == "match"
        assert row["fields"]["hiring_notice"]["value"] == statement
        source = report["sources"][row["fields"]["hiring_notice"]["source"]]
        assert source["records"][0]["kind"] == "document"
        assert source["provenance"]["source_urls"] == [
            row["fields"]["notice_url"]["value"],
            row["fields"]["employer_office_url"]["value"],
        ]
    else:
        assert check["checked"] == 0 and check["unchecked_keys"] == [row["key"]]
        assert "hiring_notice" not in row["fields"]
