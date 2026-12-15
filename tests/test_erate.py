"""The erate workflow: one page of Form 470 requests with each applicant's prior funding."""

from __future__ import annotations

import csv
import hashlib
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
        "allowable_contract_date": "2027-01-11T00:00:00.000",
        "rfp_identifier": False,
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
        "allowable_contract_date": "2027-01-11T00:00:00.000",
        "rfp_identifier": False,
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
        "allowable_contract_date": "2027-01-11T00:00:00.000",
        "rfp_identifier": True,
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270007470/141137/"
            "23068620-USAC_FCC_FORM_470_APPLICATION_270007470_CERTIFIED.pdf"
        },
    },
    {
        "application_number": "270000466",
        "billed_entity_number": "141269",
        "billed_entity_name": "KLEIN INDEPENDENT SCHOOL DISTRICT",
        "billed_entity_city": "KLEIN",
        "billed_entity_state": "TX",
        "applicant_type": "School District",
        "certified_date_time": "2026-12-11T14:42:16.000",
        "allowable_contract_date": "2027-01-08T00:00:00.000",
        "rfp_identifier": True,
        "form_version": "Original",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
            "23060615-USAC_FCC_FORM_470_APPLICATION_270000466_CERTIFIED.pdf"
        },
    },
    {
        "application_number": "270007829",
        "billed_entity_number": "142041",
        "billed_entity_name": "ABILENE INDEPENDENT SCHOOL DISTRICT",
        "billed_entity_city": "ABILENE",
        "billed_entity_state": "TX",
        "applicant_type": "School District",
        "certified_date_time": "2026-12-11T17:04:32.000",
        "allowable_contract_date": "2027-01-09T00:00:00.000",
        "rfp_identifier": True,
        "form_version": "Current",
        "form_pdf": {
            "url": "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
            "23062822-USAC_FCC_FORM_470_APPLICATION_270007829_CERTIFIED.pdf"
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
        "allowable_contract_date": "2027-01-08T00:00:00.000",
        "rfp_identifier": False,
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
        "total_pre_discount_costs": "32052",
        "funding_commitment_request": "28846.8",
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
        "total_pre_discount_costs": "29400",
        "funding_commitment_request": "26460",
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
        "total_pre_discount_costs": "22980",
        "funding_commitment_request": "20682",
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
        "total_pre_discount_costs": "27865.56",
        "funding_commitment_request": "25079",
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
        "total_pre_discount_costs": "7800",
        "funding_commitment_request": "5460",
    },
]


def _document(application_number: str, ben: str, url: str, uploaded: str) -> dict[str, object]:
    return {
        "application_number": application_number,
        "billed_entity_number": ben,
        "rfp_documents": {"url": url},
        "rfp_upload_date": uploaded,
        ":id": "row-" + hashlib.sha256(url.encode()).hexdigest()[:15],
    }


# Recorded from datahub.usac.org on 2026-12-15: every bid attachment the publisher lists
# for the Waco, Klein and Abilene applications above (2, 9 and 14 documents).
RFP_DOCS = [
    _document(
        "270007470",
        "141137",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007470/141137/"
        "23067656-Waco%20McLennan%20County%20Library%20FY2027%20Service%20Specifications%20"
        "DIA%20and%20WAN.pdf",
        "2026-12-14T14:12:31.000",
    ),
    _document(
        "270007470",
        "141137",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007470/141137/"
        "23067659-Waco%20Mclennan%20County%20Library%20FY2027%20C1%20DIA%20and%20WAN%20"
        "Pricing%20Attachment.xlsx",
        "2026-12-14T14:12:31.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/23058249-Bid%20Solicitation.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058250-Klein%20ISD%20IA%20and%20Bundled%20Transport%20Scope%20of%20Work%20"
        "KCHS%20Final.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058253-27_Klein_C1%20Pricing%20Attachment%20Internet_KCHS.xlsx",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058255-Required%20Klein%20ISD%20Forms%2010.2.26.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058257-Form%201295_Vendor%20Instructions.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058258-KISD%20Terms%20and%20Conditions.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058259-Klein%20ISD%20District%20Map.pdf",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/23058264-References_Q_45OS.xlsx",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270000466",
        "141269",
        "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
        "23058269-Terms_Catalog%20Discount_CTPA%20Q_12TX.xlsx",
        "2026-12-11T14:12:18.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059252-Bid%20Invitation%20_2026_12_10T140117.752.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059256-Conflict%20of%20Interest%20Disclosure%20Statement_002.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059261-Conflict%20of%20Interest%20Form%20CIQ.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059266-Terms%20and%20Conditions%20for%20Standard%20RFPs%209_1_2025A.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059272-Exhibit%201%20_%202%20ERate%20MSA.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059275-Form%20C1%20Pricing.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059281-Form%20C2%20Transit%20Network%20Description.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/23059284-Form%20C3.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059287-Form%20C4%20Service%20Questionaire.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059294-Form%20D%20Deviations_Exceptions.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059296-Form%20E%20General%20Representations.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/23059301-Form%20W_9.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23059304-Form%20F%20Proposers%20ERate.pdf",
        "2026-12-11T17:12:34.000",
    ),
    _document(
        "270007829",
        "142041",
        "https://publicdata.usac.org/EPC/Prd/Form470/270007829/142041/"
        "23062820-Abilene%20ISD_Bid%20Invitation_Addendum_1.pdf",
        "2026-12-12T09:12:00.000",
    ),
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
    documents: list[dict[str, object]] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    listed = RFP_DOCS if documents is None else documents

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "datahub.usac.org"
        if calls is not None:
            calls.append(request.url.path)
        params = request.url.params
        select = str(params["$select"])
        if request.url.path.endswith("/qdmp-ygft.json"):
            where = str(params["$where"])
            [listed_bens] = re.findall(r"ben in \(([^)]*)\)", where)
            bens = {value.strip("'") for value in listed_bens.split(",")}
            assert "form_version='Current'" in where
            assert "form_471_frn_status_name='Funded'" in where
            lines = [r for r in funded if r["ben"] in bens]
            offset = int(params.get("$offset", 0))
            return httpx.Response(200, json=lines[offset : offset + int(params["$limit"])])
        if select.startswith("count("):
            return httpx.Response(200, json=[{"applications": count}])
        if "rfp_documents" in select:
            where = str(params["$where"])
            [listed_apps] = re.findall(r"application_number in \(([^)]*)\)", where)
            apps = {value.strip("'") for value in listed_apps.split(",")}
            [listed_bens] = re.findall(r"billed_entity_number in \(([^)]*)\)", where)
            bens = {value.strip("'") for value in listed_bens.split(",")}
            lines = [
                r
                for r in listed
                if r["application_number"] in apps and r["billed_entity_number"] in bens
            ]
            offset = int(params.get("$offset", 0))
            return httpx.Response(200, json=lines[offset : offset + int(params["$limit"])])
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
    attachments = [row for row in report["rows"] if row["key"].startswith("rfp:")]
    assert len(leads) == 3 and len(frns) == 5 and len(attachments) == 2
    assert len({row["key"] for row in leads}) == 3
    first = leads[0]
    assert first["fields"]["application_number"]["value"] == "270007901"
    assert first["fields"]["applicant_type"]["value"] == "School"
    assert first["fields"]["form_version"]["value"] == "Original"
    assert first["fields"]["allowable_contract_date"]["value"].startswith("2027-01-11")
    assert first["fields"]["rfp_identifier"]["value"] is False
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
    assert charter["fields"]["total_pre_discount_costs"]["value"] == "7800"
    assert charter["fields"]["funding_commitment_request"]["value"] == "5460"
    assert charter["links"]["application"]["reason"].startswith(
        "The funded FRN and the Form 470 application share billed entity number"
    )
    waco = next(row for row in attachments if row["key"].startswith("rfp:270007470:"))
    assert waco["fields"]["rfp_documents"]["value"]["url"].startswith(
        "https://publicdata.usac.org/EPC/Prd/Form470/270007470/"
    )
    assert waco["fields"]["application_number"]["value"] == "270007470"
    assert waco["fields"]["billed_entity_number"]["value"] == "141137"
    assert waco["fields"]["application.billed_entity_number"]["value"] == "141137"
    assert waco["links"]["application"]["status"] == "match"
    assert waco["links"]["application"]["fields"] == [
        "application_number",
        "application.application_number",
    ]
    assert waco["fields"]["rfp_documents"]["source"] == 3
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["considered"] == 3 and step["checked"] == 3 and step["verified"] == 3
    funded_call = report["sources"][2]["call"]
    where = funded_call["options"]["where"]
    assert "funding_year='2026'" in where
    for ben in ("'140635'", "'141137'", "'221768'"):
        assert ben in where
    documents_call = report["sources"][3]["call"]
    document_where = documents_call["options"]["where"]
    assert "'270007470'" in document_where and "'270007901'" in document_where
    assert "'141137'" in document_where
    assert "270007987" not in document_where


def test_erate_reports_applicants_without_prior_funding_as_gaps(settings):
    with api(settings, usac_handler(APPLICATIONS, [])) as client:
        report = (
            client.post(RUN, json={**ERATE, "inputs": {**INPUTS, "page": 2}})
            .raise_for_status()
            .json()
        )
    assert report["status"] == "partial" and report["coverage"]["total"] == 30
    leads = [row for row in report["rows"] if row["key"].startswith("form470:")]
    assert [row["key"] for row in leads] == [
        "form470:270000466",
        "form470:270007829",
        "form470:270007987",
    ]
    assert all("No funded 2026 FRN" in row["gaps"]["prior_funding"] for row in leads)
    attachments = [row for row in report["rows"] if row["key"].startswith("rfp:")]
    assert len(attachments) == 23 and not any("bid_documents" in row["gaps"] for row in leads)
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["considered"] == 3 and step["checked"] == 3 and step["verified"] == 0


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
        assert len(rows) == 10
        citation = json.loads(rows[0]["field_sources"])["application_number"]
        assert citation["provider"] == "socrata" and citation["path"] == "facts.application_number"
        second = (
            client.post(RUN, json={**ERATE, "previous": first["snapshot"]})
            .raise_for_status()
            .json()
        )
        assert second["changes"]["unchanged"] == 10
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
    assert report["status"] == "complete" and len(report["rows"]) == 30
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
    assert report["status"] == "partial" and len(report["rows"]) == 5
    step = report["coverage"]["investigations"]["prior_funding"]
    assert step["checked"] == 0 and len(step["unchecked_keys"]) == 3
    assert all(
        "Could not check" in row["gaps"]["prior_funding"]
        for row in report["rows"]
        if row["key"].startswith("form470:")
    )


def test_erate_reads_all_bid_attachments_across_publisher_pages(settings):
    multi = [APPLICATIONS[2], APPLICATIONS[3], APPLICATIONS[4]]
    with api(settings, usac_handler(multi, FUNDED)) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    attachments = [row for row in report["rows"] if row["key"].startswith("rfp:")]
    assert len(attachments) == 25 and len({row["key"] for row in attachments}) == 25
    assert report["sources"][4]["call"]["options"]["offset"] == 20
    assert report["sources"][3]["call"]["options"]["limit"] == 20
    klein = [row for row in attachments if row["key"].startswith("rfp:270000466:")]
    abilene = [row for row in attachments if row["key"].startswith("rfp:270007829:")]
    assert len(klein) == 9 and len(abilene) == 14
    assert all(row["links"]["application"]["status"] == "match" for row in attachments)
    assert all(
        row["fields"]["application.billed_entity_number"]["value"] == "141269" for row in klein
    )


def test_erate_preserves_leads_when_the_document_publisher_fails(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        if "rfp_documents" in str(request.url.params["$select"]):
            return httpx.Response(500)
        return usac_handler(APPLICATIONS[:3], FUNDED)(request)

    with api(settings, handler) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    assert report["status"] == "partial"
    leads = [row for row in report["rows"] if row["key"].startswith("form470:")]
    assert len(leads) == 3 and not any(row["key"].startswith("rfp:") for row in report["rows"])
    waco = next(row for row in leads if row["key"] == "form470:270007470")
    assert waco["gaps"]["bid_documents"] == "Could not confirm this application's bid documents."
    assert not any("bid_documents" in row["gaps"] for row in leads if row["key"] != waco["key"])


def test_erate_excludes_bid_attachments_that_are_not_exact_publisher_links(settings):
    sabotaged = [
        {
            "application_number": "270007470",
            "billed_entity_number": "141137",
            "rfp_documents": {
                "url": "https://elsewhere.example.com/Form470/270007470/solicitation.pdf"
            },
            "rfp_upload_date": "2026-12-14T14:12:31.000",
        },
        RFP_DOCS[0],
        dict(RFP_DOCS[0]),
        # A service line without an attachment is normal publisher output, not a mismatch.
        {
            "application_number": "270007901",
            "billed_entity_number": "221768",
            "rfp_documents": None,
            "rfp_upload_date": None,
            ":id": "row-null-no-attachment",
        },
    ]
    with api(settings, usac_handler(APPLICATIONS[:3], FUNDED, documents=sabotaged)) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    attachments = [row for row in report["rows"] if row["key"].startswith("rfp:")]
    assert len(attachments) == 1
    limitations = report["coverage"]["limitations"]
    assert any("did not match its application" in note for note in limitations)
    assert any("more than once" in note for note in limitations)
    assert not any("valid application number" in note for note in limitations)


def test_erate_marks_listed_attachments_the_publisher_never_served(settings):
    with api(settings, usac_handler([APPLICATIONS[2]], FUNDED, documents=[])) as client:
        report = client.post(RUN, json=ERATE).raise_for_status().json()
    [lead] = [row for row in report["rows"] if row["key"].startswith("form470:")]
    assert lead["key"] == "form470:270007470"
    assert lead["gaps"]["bid_documents"] == (
        "The publisher listed no readable bid attachment for this application."
    )
    assert report["status"] == "partial"
