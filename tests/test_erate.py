"""The erate workflow: one page of Form 470 requests with each applicant's prior funding."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.workflow_models import parse_workflow_request

RUN = "/v1/workflows/run"
EXPORT = "/v1/workflows/export"
INPUTS = {
    "state": "TX",
    "funding_year": 2027,
    "start_date": "2026-12-08",
    "end_date": "2026-12-14",
}
ERATE = {"workflow": "erate", "inputs": INPUTS, "limit": 3}

# Recorded from datahub.usac.org on 2026-12-15: the certified Category 1 internet-access
# Form 470 applications for Texas, funding year 2027, certified 2026-12-08..2026-12-14.
APPLICATIONS = [
    {
        "application_number": "270007901",
        "billed_entity_number": "221768",
        "billed_entity_name": "KATHERINE ANNE PORTER SCHOOL",
        "billed_entity_city": "WIMBERLEY",
        "billed_entity_state": "TX",
        "applicant_type": "School",
        "certified_date_time": "2026-12-14T16:44:33.000",
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270007901/221768/"
            "23069998-USAC_FCC_FORM_470_APPLICATION_270007901_CERTIFIED.pdf"
        },
    },
    {
        "application_number": "270008382",
        "billed_entity_number": "140635",
        "billed_entity_name": "LIBERTY-EYLAU INDEP SCH DIST",
        "billed_entity_city": "TEXARKANA",
        "billed_entity_state": "TX",
        "applicant_type": "School District",
        "certified_date_time": "2026-12-14T14:57:45.000",
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270008382/140635/"
            "23068734-USAC_FCC_FORM_470_APPLICATION_270008382_CERTIFIED.pdf"
        },
    },
    {
        "application_number": "270007470",
        "billed_entity_number": "141137",
        "billed_entity_name": "WACO-MCLENNAN COUNTY LIBRARY",
        "billed_entity_city": "WACO",
        "billed_entity_state": "TX",
        "applicant_type": "Library System",
        "certified_date_time": "2026-12-14T14:51:30.000",
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270007470/141137/"
            "23068620-USAC_FCC_FORM_470_APPLICATION_270007470_CERTIFIED.pdf"
        },
    },
    {
        "application_number": "270007987",
        "billed_entity_number": "141505",
        "billed_entity_name": "JOE BARNHART BEE COUNTY LIBRARY",
        "billed_entity_city": "BEEVILLE",
        "billed_entity_state": "TX",
        "applicant_type": "Library System",
        "certified_date_time": "2026-12-13T17:22:51.000",
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270007987/141505/"
            "23069877-USAC_FCC_FORM_470_APPLICATION_270007987_CERTIFIED.pdf"
        },
    },
]

FUNDED = [
    {
        "funding_request_number": "2699021380",
        "ben": "140635",
        "organization_name": "Liberty-Eylau ISD",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": "Cable One, Inc.",
        "service_start_date": "2026-07-01T00:00:00.000",
        "contract_expiration_date": "2028-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    },
    {
        "funding_request_number": "2699021382",
        "ben": "140635",
        "organization_name": "Liberty-Eylau ISD",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": "Network USA LLC",
        "service_start_date": "2026-07-01T00:00:00.000",
        "contract_expiration_date": "2028-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    },
    {
        "funding_request_number": "2699002048",
        "ben": "141137",
        "organization_name": "Waco-McLennan County Library",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": "Grande Communications Networks, LLC",
        "service_start_date": "2026-07-01T00:00:00.000",
        "contract_expiration_date": "2030-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    },
    {
        "funding_request_number": "2699002050",
        "ben": "141137",
        "organization_name": "Waco-McLennan County Library",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": "Southwestern Bell Telephone Company",
        "service_start_date": "2026-07-01T00:00:00.000",
        "contract_expiration_date": "2027-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    },
    {
        "funding_request_number": "2699044486",
        "ben": "221768",
        "organization_name": "Katherine Anne Porter School",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": "Charter Communications Operating, LLC",
        "service_start_date": "2026-08-15T00:00:00.000",
        "contract_expiration_date": "2027-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    },
]


def api(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def usac_handler(
    applications: list[dict[str, object]],
    funded: list[dict[str, object]],
    count: str = "30",
    calls: list[str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "datahub.usac.org"
        if calls is not None:
            calls.append(request.url.path)
        params = request.url.params
        if request.url.path.endswith("/qdmp-ygft.json"):
            where = str(params["$where"])
            [listed] = re.findall(r"ben in \(([^)]*)\)", where)
            bens = {value.strip("'") for value in listed.split(",")}
            assert "form_version='Current'" in where
            assert "form_471_frn_status_name='Funded'" in where
            lines = [r for r in funded if r["ben"] in bens]
            offset = int(params.get("$offset", 0))
            return httpx.Response(200, json=lines[offset : offset + int(params["$limit"])])
        select = str(params["$select"])
        if select.startswith("count("):
            return httpx.Response(200, json=[{"applications": count}])
        offset = int(str(params.get("$offset", 0)))
        limit = int(str(params["$limit"]))
        return httpx.Response(200, json=applications[offset : offset + limit])

    return handler


def test_erate_preview_publishes_a_safe_projection_offline(settings):
    def offline(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected publisher request to {request.url.host}")

    with api(settings, offline) as client:
        report = client.post(RUN, json={**ERATE, "preview": True}).raise_for_status().json()
        assert report["status"] == "preview" and report["sources"] == []
        assert (
            parse_workflow_request(report["recipe"]).query_hash()
            == parse_workflow_request(ERATE).query_hash()
        )
        [page, count] = report["calls"]
        assert page["provider"] == "socrata" and page["capability"] == "records.query"
        assert page["options"]["site"] == "usac"
        assert page["options"]["dataset_id"] == "jt8s-3q52"
        assert page["options"]["limit"] == 3 and page["options"]["offset"] == 0
        select = page["options"]["select"]
        assert select.startswith("distinct application_number")
        projection = select.lower() + " " + str(page["options"]["where"]).lower()
        for personal in ("contact", "phone", "email", "address1", "authorized_person"):
            assert personal not in projection, personal
        assert count["options"]["select"].startswith("count(distinct application_number)")
        assert count["options"]["where"] == page["options"]["where"]
        listing = client.get("/v1/workflows").raise_for_status().json()
        erate = next(item for item in listing if item["id"] == "erate")
        example = erate["example"]["inputs"]
        assert {k: v for k, v in example.items() if k != "page"} == INPUTS
        assert example["page"] == 1 and erate["limitations"]
        assert "contact" not in json.dumps(erate["input_schema"])


def test_erate_returns_one_lead_per_application_with_linked_prior_funding(settings):
    with api(settings, usac_handler(APPLICATIONS[:3], FUNDED)) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    assert report["status"] == "complete"
    assert report["coverage"]["total"] == 30
    leads = [row for row in report["rows"] if row["key"].startswith("form470:")]
    frns = [row for row in report["rows"] if row["key"].startswith("frn:")]
    assert len(leads) == 3 and len(frns) == 5
    assert len({row["key"] for row in leads}) == 3
    first = leads[0]
    assert first["fields"]["application_number"]["value"] == "270007901"
    assert first["fields"]["applicant_type"]["value"] == "School"
    assert first["fields"]["form_version"]["value"] == "Original"
    pdf = first["fields"]["form_pdf"]["value"]
    assert pdf["url"].startswith("https://publicdata.usac.org/")
    assert "270007901" in pdf["url"] and not first["gaps"]
    assert first["fields"]["form_pdf"]["source"] == 0
    linked = [row for row in frns if row["links"]["application"]["status"] == "match"]
    assert len(linked) == 5
    charter = next(row for row in frns if row["key"] == "frn:2699044486")
    assert charter["fields"]["spin_name"]["value"] == "Charter Communications Operating, LLC"
    assert charter["fields"]["contract_expiration_date"]["value"].startswith("2027-06-30")
    assert charter["fields"]["ben"]["value"] == "221768"
    assert charter["fields"]["application.billed_entity_number"]["value"] == "221768"
    assert charter["fields"]["application.billed_entity_number"]["source"] == 0
    assert charter["links"]["application"]["reason"].startswith(
        "The funded FRN and the Form 470 application share billed entity number"
    )
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["considered"] == 3 and step["checked"] == 3 and step["verified"] == 3
    funded_call = report["sources"][2]["call"]
    where = funded_call["options"]["where"]
    assert "funding_year='2026'" in where
    for ben in ("'140635'", "'141137'", "'221768'"):
        assert ben in where


def test_erate_reports_applicants_without_prior_funding_as_gaps(settings):
    with api(settings, usac_handler(APPLICATIONS, [])) as client:
        report = (
            client.post(RUN, json={**ERATE, "inputs": {**INPUTS, "page": 2}})
            .raise_for_status()
            .json()
        )
    assert report["status"] == "partial" and report["coverage"]["total"] == 30
    [lead] = [row for row in report["rows"] if row["key"].startswith("form470:")]
    assert lead["fields"]["billed_entity_number"]["value"] == "141505"
    assert "No funded 2026 FRN" in lead["gaps"]["prior_funding"]
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["considered"] == 1 and step["checked"] == 1 and step["verified"] == 0


def test_erate_out_of_range_page_states_the_total_instead_of_a_false_zero(settings):
    calls: list[str] = []
    with api(settings, usac_handler([], FUNDED, calls=calls)) as client:
        report = (
            client.post(RUN, json={**ERATE, "inputs": {**INPUTS, "page": 11}})
            .raise_for_status()
            .json()
        )
    assert report["status"] == "empty" and report["rows"] == []
    assert report["coverage"]["total"] == 30
    assert any(
        "Page 11 starts past the 30 matching applications" in note
        for note in report["coverage"]["limitations"]
    )


def test_erate_refreshes_a_page_and_exports_it_as_csv(settings):
    with api(settings, usac_handler(APPLICATIONS[:3], FUNDED)) as client:
        first = client.post(RUN, json=ERATE).raise_for_status().json()
        export = client.post(EXPORT, json=first)
        assert export.status_code == 200 and export.headers["X-Pergamon-Status"] == "complete"
        rows = list(csv.DictReader(io.StringIO(export.text)))
        assert len(rows) == 8
        citation = json.loads(rows[0]["field_sources"])["application_number"]
        assert citation["provider"] == "socrata" and citation["path"] == "facts.application_number"
        second = (
            client.post(RUN, json={**ERATE, "previous": first["snapshot"]})
            .raise_for_status()
            .json()
        )
        assert second["changes"]["unchanged"] == 8
        assert not second["changes"]["added"] and not second["changes"]["removed"]


@pytest.mark.parametrize(
    "inputs",
    [
        {**INPUTS, "state": "tx"},
        {**INPUTS, "state": "TEXAS"},
        {**INPUTS, "start_date": "2026-12-14", "end_date": "2026-12-08"},
        {**INPUTS, "funding_year": 2015},
        {**INPUTS, "page": 0},
        {**INPUTS, "billed_entity_number": "221768"},
    ],
)
def test_erate_rejects_invalid_inputs(settings, inputs):
    with api(settings, usac_handler(APPLICATIONS[:3], FUNDED)) as client:
        response = client.post(RUN, json={"workflow": "erate", "inputs": inputs, "limit": 3})
    assert response.status_code == 422


def test_erate_follows_prior_funding_past_the_first_twenty_lines(settings):
    lines = [{**FUNDED[0], "funding_request_number": str(i)} for i in range(20)]
    with api(settings, usac_handler(APPLICATIONS[:3], lines + FUNDED)) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    assert report["status"] == "complete" and len(report["rows"]) == 28
    assert report["sources"][3]["call"]["options"]["offset"] == 20
    assert report["coverage"]["investigations"]["prior_funding"]["verified"] == 3
    assert any("inputs.page=2" in s for s in report["coverage"]["limitations"])


def test_erate_preserves_leads_when_funding_is_unavailable(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/qdmp-ygft.json"):
            return httpx.Response(500)
        return usac_handler(APPLICATIONS[:3], FUNDED)(request)

    with api(settings, handler) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    assert report["status"] == "partial" and len(report["rows"]) == 3
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["checked"] == 0 and len(step["unchecked_keys"]) == 3
    assert all("Could not check" in row["gaps"]["prior_funding"] for row in report["rows"])
