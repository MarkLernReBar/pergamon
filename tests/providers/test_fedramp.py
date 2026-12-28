from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.fedramp import build_adapters

BASE = "/FedRAMP/marketplace-fedramp-gov-data/main/"
LISTINGS = "fedramp-frc-cso-pkg.json"
STATUSES = "fedramp-status-changelog.json"
LETTERS = "fedramp-atos.json"
AGENCIES = "fedramp-agencies.json"
OLDER = "data.json"

Files = dict[str, Any]


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def _listing(key: str, provider: str, name: str, **changes: Any) -> dict[str, Any]:
    return {
        "serviceIdentification": {
            "fedRampPackageId": "TBD",
            "providerName": provider,
            "serviceName": name,
            "serviceAcronym": changes.get("acronym", ""),
            "serviceDescription": changes.get("description", f"{name} for agencies."),
            "certificationType": "Rev5",
            "website": changes.get("website", ""),
            "ueiNumber": changes.get("uei", ""),
        },
        "serviceProperties": {
            "serviceType": changes.get("models", ["SaaS"]),
            "deploymentModel": "Public Cloud",
            "businessCategory": changes.get("categories"),
        },
        "contactInformation": [
            {
                "contactType": "Security",
                "contactName": "Sam Sample",
                "contactEmail": "security@example.org",
            },
            changes.get("sales", {"contactType": "Sales"}),
        ],
        "certifiedServices": changes.get("services"),
        "assessor": changes.get("assessor"),
        "ZD_frid_retro": key,
    }


def _change(key: str, status: str, day: str, grade: str = "Class C") -> dict[str, Any]:
    return {
        "product_id": key,
        "cert_type": "Rev5",
        "cert_path": "Agency",
        "cert_class": grade,
        "from_status": "",
        "to_status": status,
        "transition_date": f"{day}T05:00:00.000Z",
        "recorded_date": "2026-04-22T18:26:43.593Z",
    }


def _letter(
    key: str, agency: str, day: str, ends: str = "", *, active: bool = True
) -> dict[str, Any]:
    return {
        "product_id": key,
        "agency_id": agency,
        "is_active": active,
        "is_reuse": True,
        "ato_date": f"{day}T05:00:00.000Z" if day else "",
        "exp_date": f"{ends}T05:00:00.000Z" if ends else "",
    }


def _agency(key: str, parent: str, sub: str, short: str) -> dict[str, Any]:
    return {
        "id": key,
        "parent_agency_id": key[:6],
        "sub_agency_id": key[7:],
        "parent_agency_name": parent,
        "sub_agency_name": sub,
        "abbreviation": short,
        "website": f"https://www.{short.casefold()}.example.gov/" if short else "",
    }


def _older(key: str, provider: str, name: str, level: str, small: str) -> dict[str, Any]:
    return {
        "id": key,
        "csp": provider,
        "cso": name,
        "status": "FedRAMP Authorized",
        "impact_level": level,
        "small_business": small,
        "leveraged_systems": [],
        "service_model": ["SaaS"],
        "deployment_model": "Public Cloud",
        "business_function": [""],
        "service_desc": "Older text.",
        "website": "https://older.example.org",
        "uei": "",
        "sales_email": "older-sales@example.org ",
        "security_email": "older-security@example.org",
        "independent_assessor": "Coalfire Systems, Inc.",
        "all_others": [""],
    }


def _mapping(key: str, agency: str, parent: str, sub: str, day: str, ends: str) -> dict[str, Any]:
    return {
        "id": key,
        "agency_id": agency[:6],
        "parent": parent,
        "sub_id": agency if len(agency) > 6 else "",
        "sub": sub,
        "ato_date": f"{day}T20:00:00.000Z",
        "exp_date": f"{ends}T20:00:00.000Z" if ends else "",
    }


VA, DOD, HHS = (
    "Department of Veterans Affairs",
    "Department of Defense",
    "Department of Health and Human Services",
)


def _files() -> Files:
    def export(table: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        metadata = {"export_timestamp": "2026-12-24T05:03:12.088Z", "total_entries": len(rows)}
        return {"metadata": metadata, "data": {table: rows}}

    cloud = _older("F1000000003", "Amazon", "AWS US East/West", "Moderate", "No")
    # On a platform's record the older file lists the products that run on it, itself included.
    cloud["leveraged_systems"] = [{"id": "F1000000001"}, {"id": "F1000000003"}]
    reuse = _mapping("F1000000001", "22-036", VA, "", "2025-09-15", "2027-09-17")
    first = _mapping("F1000000006", "22-016", DOD, "", "2025-01-01", "")
    del first["sub_id"]
    # Today's list gives this ID to another office.
    moved = _mapping("F1000000003", "22-016-50", DOD, "Naval Systems Sea Command", "2025-01-01", "")
    return {
        LISTINGS: export(
            "frc-cso-pkg",
            [
                _listing(
                    "F1000000001",
                    "Okta",
                    "Okta IDaaS Regulated Cloud",
                    description="Identity<br>&amp; access\u200b  management. " + "word " * 100,
                    website="https://www.okta.com/",
                    uei="abc123def456",
                    models=["SaaS", "PaaS"],
                    categories=["Collaboration"],
                    sales={
                        "contactType": "Sales",
                        "contactName": "Pat Placeholder",
                        "contactEmail": "gov-sales@example.org",
                        "contactPhone": "202-555-0100",
                    },
                    assessor={"name": "Coalfire Systems, Inc."},
                    services=[{"serviceName": "Single Sign-On"}],
                ),
                _listing(
                    "F1000000002",
                    "ServiceNow",
                    "Government Community Cloud",
                    website="https://https:/broken",
                    uei="N/A",
                    sales={"contactType": "Sales", "email": "hello@example.org"},
                ),
                _listing(
                    "F1000000003",
                    "Amazon Web Services, Inc.",
                    "AWS US East/West",
                    models=["IaaS"],
                    website="https://gov.example.net/cloud",
                ),
                _listing("FR2700000004", "Newcomer", "Newcomer Cloud"),
                _listing("FR2700000005", "Starter", "Starter App"),
            ],
        ),
        STATUSES: export(
            "certprocessstatuschangelog",
            [
                # Out of date order on purpose.
                _change("F1000000001", "FedRAMP Certified", "2017-04-26", "Class D"),
                _change("F1000000001", "FedRAMP Ready", "2016-01-05"),
                _change("F1000000001", "FedRAMP Certified (In Remediation)", "2026-07-22"),
                _change("F1000000001", "FedRAMP Certified", "2026-09-02"),
                _change("F1000000002", "FedRAMP Certified", "2016-05-05"),
                _change("F1000000003", "FedRAMP Certified", "2013-05-01"),
                _change("FR2700000004", "FedRAMP Certified", "2026-12-01", "Class A"),
                _change("FR2700000005", "Initial Implementation", "2026-12-02", "Unknown"),
                _change("F1000000006", "FedRAMP Certified", "2015-01-01"),
                _change("F1000000006", "No Status Found (Delisted)", "2026-11-20"),
            ],
        ),
        LETTERS: export(
            "atos",
            [
                _letter("F1000000001", "22-005", "2018-02-01"),
                _letter("F1000000001", "22-005", "2024-03-01", "2027-03-01"),
                _letter("F1000000001", "22-005-04", "2020-06-01", "2023-06-01"),
                _letter("F1000000001", "22-016-01", "2019-01-01", active=False),
                _letter("F1000000001", "22-000", "2025-01-01"),
                _letter("F1000000002", "22-036", "2926-12-06"),
                _letter("F1000000002", "22-005-04", "2021-01-01"),
                _letter("F1000000003", "22-005-04", "2021-01-01"),
                _letter("F1000000006", "22-036", "2015-01-01"),
            ],
        ),
        AGENCIES: export(
            "agencies",
            [
                _agency("22-000", "[Placeholder Agency]", "", "[PH]"),
                _agency("22-005", HHS, "", "HHS"),
                _agency("22-005-04", HHS, "Centers for Disease Control and Prevention", "CDC"),
                _agency("22-016", DOD, "", "DOD"),
                _agency("22-016-01", DOD, "Defense Information Systems Agency", "DISA"),
                _agency("22-016-50", DOD, "Defense Contract Management Agency", "DCMA"),
                _agency("22-036", VA, "", "VA"),
            ],
        ),
        OLDER: {
            "meta": {"last_change": "2026-11-16T02:27:34.883Z"},
            "data": {
                "Products": [
                    _older("F1000000001", "Okta", "Okta IDaaS Regulated Cloud", "Moderate", "No"),
                    _older("F1000000002", "ServiceNow", "Gov Cloud", "High", "Yes"),
                    cloud,
                    _older("F1000000006", "Gone Corp", "Gone Cloud", "High", "Yes"),
                    _older("F1000000007", "Orphan", "Orphan Cloud", "High", "Yes"),
                ],
                "AtoMapping": [first],
                "ReuseMapping": [
                    reuse,
                    moved,
                    # The daily file already covers this pair, and ended the next one.
                    _mapping("F1000000001", "22-005", HHS, "", "2010-01-01", ""),
                    _mapping(
                        "F1000000001",
                        "22-016-01",
                        DOD,
                        "Defense Information Systems Agency",
                        "2019-01-01",
                        "",
                    ),
                    _mapping(
                        "F1000000003",
                        "22-005-04",
                        HHS,
                        "Centers for Disease Control & Prevention",
                        "2010-01-01",
                        "",
                    ),
                ],
            },
        },
    }


def _add(files: Files, name: str, *rows: dict[str, Any]) -> None:
    (table,) = files[name]["data"].values()
    table += rows
    files[name]["metadata"]["total_entries"] = len(table)


def _adapter(settings: Settings, files: Files | None = None, missing: tuple[int, str] = (200, "")):
    content = _files() if files is None else files
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "raw.githubusercontent.com"
        assert request.url.path.startswith(BASE)
        name = request.url.path.removeprefix(BASE)
        if name == missing[1]:
            return httpx.Response(missing[0])
        return httpx.Response(200, json=content[name])

    http = HttpGateway(settings, transport=httpx.MockTransport(handle), resolve_dns=False)
    (adapter,) = build_adapters(settings, http)
    return adapter, seen


async def _get(settings: Settings, key: str, files: Files | None = None) -> dict[str, Any]:
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.get", {"fedramp_id": key})
    return {**result.data["product"], "note": result.data["note"]}


async def _search(settings: Settings, files: Files | None = None, **options: Any) -> list[str]:
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", options)
    assert result.data["total"] == len(result.data["products"])
    return [row["fedramp_id"] for row in result.data["products"]]


async def test_a_product_row_field_by_field(settings: Settings) -> None:
    adapter, seen = _adapter(settings)
    result = await call_adapter(adapter, "products.search", {"query": "okta"})
    (row,) = result.data["products"]
    description = row.pop("description")
    assert description.startswith("Identity<br>&amp; access\u200b  management. word")
    assert description.endswith("word...") and len(description) <= 303
    assert "Long descriptions are cut here. products.get has the full text." in result.data["note"]
    assert row == {
        "fedramp_id": "F1000000001",
        "provider": "Okta",
        "product": "Okta IDaaS Regulated Cloud",
        "status": "FedRAMP Certified",
        "status_since": "2026-09-02",
        "authorized_on": "2017-04-26",
        "certification_class": "Class C",
        "certification_type": "Rev5",
        "certification_path": "Agency",
        "impact_level": "Moderate",
        "service_models": ["SaaS", "PaaS"],
        "deployment_model": "Public Cloud",
        "business_categories": ["Collaboration"],
        "assessor": "Coalfire Systems, Inc.",
        "small_business": False,
        "uei": "abc123def456",
        "website": "https://www.okta.com/",
        "sales_email": "gov-sales@example.org",
        "sales_phone": "202-555-0100",
        "contacts": [
            {"purpose": "Security", "name": "Sam Sample", "email": "security@example.org"},
            {
                "purpose": "Sales",
                "name": "Pat Placeholder",
                "email": "gov-sales@example.org",
                "phone": "202-555-0100",
            },
            {"purpose": "Sales", "email": "older-sales@example.org", "source": "older file"},
            {"purpose": "Security", "email": "older-security@example.org", "source": "older file"},
        ],
        "names_label": "Names in this record may be people.",
        "description_cut": True,
        "in_latest_export": True,
        "record_url": "https://marketplace.fedramp.gov/products/F1000000001",
        "earlier_fedramp_id": None,
        "replaced_by_fedramp_id": None,
        "agency_count": 3,
        "expired_agency_count": 1,
        "agencies": ["Centers for Disease Control and Prevention", HHS, VA],
        "agencies_only_in_older_file": [VA],
    }
    (item,) = result.primitives
    assert item.kind == "product"
    assert (item.name, item.brand) == ("Okta IDaaS Regulated Cloud", "Okta")
    assert item.identifiers == {
        "fedramp_id": "F1000000001",
        "uei": "ABC123DEF456",
        "domain": "okta.com",
    }
    assert item.url == row["record_url"]
    assert item.attributes["sales_email"] == "gov-sales@example.org"
    assert result.data["exported_on"] == "2026-12-24"
    assert result.data["older_file_dated"] == "2026-11-15"
    for words in ("2026-12-24", "2026-11-15", "out of date", "does not prove a purchase"):
        assert words in result.data["note"]
    assert {request.url.path for request in seen} == {
        BASE + name for name in (LISTINGS, STATUSES, LETTERS, AGENCIES, OLDER)
    }
    assert result.source_urls[0] == "https://marketplace.fedramp.gov/"
    assert f"https://raw.githubusercontent.com{BASE}{LETTERS}" in result.source_urls
    assert result.cache_ttl_seconds == 21_600


async def test_every_kind_of_contact_is_returned_with_its_purpose(settings: Settings) -> None:
    files = _files()
    row = files[LISTINGS]["data"]["frc-cso-pkg"][3]
    row["contactInformation"] = [
        {"contactType": "Security", "emailAddress": "safe@example.org"},
        {"contactType": "Sales", "firstName": "Pat", "lastName": "Placeholder", "phone": None},
        {
            "contactType": "Billing",
            "pointOfContactName": "Sam Sample",
            "contactRole": "Clerk",
            "address": "1 Sample Street",
        },
    ]
    official = {"name": "Ola Official", "title": "CEO", "email": "ola@example.org"}
    row["packageMetadata"] = {"accountableOfficial": official}
    row["metadata"] = {"responsibleOfficial": "Rae Responsible, CISO", "version": "1"}
    row["assessor"] = {"name": "Tester", "leadAssessor": "Lee Lead"}
    row["contacts"] = {"support": {"name": "Help Desk", "email": "help@example.org"}}
    expected = [
        {"purpose": "Security", "email": "safe@example.org"},
        {"purpose": "Sales", "firstName": "Pat", "lastName": "Placeholder"},
        {
            "purpose": "Billing",
            "name": "Sam Sample",
            "title": "Clerk",
            "address": "1 Sample Street",
        },
        {"purpose": "Lead assessor", "text": "Lee Lead"},
        {"purpose": "Accountable official", **official},
        {"purpose": "Responsible official", "text": "Rae Responsible, CISO"},
        {"purpose": "support", "name": "Help Desk", "email": "help@example.org"},
    ]
    adapter, _ = _adapter(settings, files)
    found = await call_adapter(adapter, "products.search", {"query": "newcomer"})
    one = await call_adapter(adapter, "products.get", {"fedramp_id": "FR2700000004"})
    for product in (found.data["products"][0], one.data["product"]):
        assert product["contacts"] == expected
        assert product["names_label"] == "Names in this record may be people."


async def test_only_records_with_names_are_labelled(settings: Settings) -> None:
    files = _files()
    files[LISTINGS]["data"]["frc-cso-pkg"][3]["contactInformation"] = [
        {"contactType": "Sales", "contactEmail": "sales@example.org"}
    ]
    assert "names_label" not in await _get(settings, "FR2700000004", files)


async def test_the_files_are_read_once(settings: Settings) -> None:
    adapter, seen = _adapter(settings)
    await call_adapter(adapter, "products.search", {"query": "okta"})
    await call_adapter(adapter, "agencies.search", {"query": "VA"})
    assert len(seen) == 5


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"query": "OKTA, Inc."}, ["F1000000001"]),
        ({"query": "okta.com"}, ["F1000000001"]),
        ({"query": "https://www.Okta.com/pricing"}, ["F1000000001"]),
        ({"query": "example.net"}, ["F1000000003"]),
        ({"query": "www.gov.example.net"}, ["F1000000003"]),
        ({"query": "ample.net"}, []),
        ({"query": "http://[broken"}, []),
        ({"query": "cloud regulated"}, ["F1000000001"]),
        ({"query": "service now"}, ["F1000000002"]),
        ({"query": "okt"}, []),
        ({"query": "%%"}, []),
        ({"agency": "VA"}, ["F1000000001", "F1000000002"]),
        ({"agency": "V.A."}, ["F1000000001", "F1000000002"]),
        ({"agency": "Dept. of Veterans Affairs"}, ["F1000000001", "F1000000002"]),
        ({"agency": "cdc"}, ["F1000000001", "F1000000002", "F1000000003"]),
        ({"agency": "HHS"}, ["F1000000001", "F1000000002", "F1000000003"]),
        ({"agency": "DISA"}, []),
        ({"agency": "Health"}, ["F1000000001", "F1000000002", "F1000000003"]),
        ({"status": "authorized"}, ["F1000000001", "F1000000002", "F1000000003", "FR2700000004"]),
        ({"status": "initial_implementation"}, ["FR2700000005"]),
        ({"status": "delisted"}, ["F1000000006"]),
        ({"status": "ready"}, []),
        ({"impact_level": "high"}, ["F1000000002", "F1000000007"]),
        ({"certification_class": "A"}, ["FR2700000004"]),
        ({"service_model": "PaaS"}, ["F1000000001"]),
        # The daily file names no assessor for the other two. The older file does.
        ({"assessor": "coalfire"}, ["F1000000001", "F1000000002", "F1000000003", "F1000000007"]),
        ({"small_business": True}, ["F1000000002", "F1000000007"]),
        ({"small_business": False}, ["F1000000001", "F1000000003"]),
        ({"uei": "abc123DEF456"}, ["F1000000001"]),
        ({"agency": "HHS", "service_model": "IaaS", "impact_level": "moderate"}, ["F1000000003"]),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], expected: list[str]) -> None:
    assert await _search(settings, **options) == expected


async def test_a_department_match_shows_which_office_signed(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.search", {"agency": "HHS", "query": "okta"})
    assert result.data["products"][0]["matching_authorizations"] == [
        {
            "agency": "Centers for Disease Control and Prevention",
            "parent_agency": HHS,
            "abbreviation": "CDC",
            "first_authorized_on": "2020-06-01",
            "latest_authorized_on": "2020-06-01",
            "expires_on": "2023-06-01",
            "expired": True,
            "as_of": "2026-12-24",
        },
        {
            "agency": HHS,
            "parent_agency": None,
            "abbreviation": "HHS",
            "first_authorized_on": "2018-02-01",
            "latest_authorized_on": "2024-03-01",
            "expires_on": "2027-03-01",
            "expired": False,
            "as_of": "2026-12-24",
        },
    ]


async def test_notes_explain_what_a_search_left_out(settings: Settings) -> None:
    adapter, _ = _adapter(settings)

    async def note(**options: Any) -> str:
        return str((await call_adapter(adapter, "products.search", options)).data["note"])

    assert "No agency in FedRAMP's list matches Narnia" in await note(agency="Narnia")
    ended = await note(agency="DISA")
    assert "DISA matched Defense Information Systems Agency. FedRAMP has no active" in ended
    assert "No product in the FedRAMP Marketplace files fits" in await note(query="nothing")
    high = await note(impact_level="high")
    assert "Delisted products that also fit: 1." in high
    assert "2 more otherwise fit but have no known impact level" in high
    assert "Delisted" not in await note(impact_level="moderate")
    assert "2 more otherwise fit but have no known small business" in await note(
        small_business=True
    )
    assert "2 more otherwise fit but have no known assessor" in await note(assessor="Coalfire")
    assert "but have no" not in await note(query="okta", assessor="Coalfire")


async def test_pages_run_to_the_end_without_repeats(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    ids: list[str] = []
    offset, sizes = 0, []
    while True:
        result = await call_adapter(
            adapter, "products.search", {"status": "authorized", "limit": 1, "offset": offset}
        )
        assert result.page is not None and result.page.total == result.data["total"] == 4
        ids += [item.id for item in result.primitives]
        sizes.append(result.data["count"])
        if result.page.next_cursor is None or len(sizes) > 4:
            break
        offset = int(result.page.next_cursor)
    assert sizes == [1, 1, 1, 1]
    assert len(set(ids)) == 4
    past = await call_adapter(
        adapter, "products.search", {"status": "authorized", "offset": offset + 50}
    )
    assert past.data["products"] == [] and past.page.next_cursor is None


async def test_unusable_cells_come_back_as_text_and_blank_ones_as_null(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.search", {"query": "servicenow"})
    (row,) = result.data["products"]
    assert (row["uei"], row["website"], row["sales_phone"]) == (
        "N/A",
        "https://https:/broken",
        None,
    )
    assert row["business_categories"] == []
    assert row["sales_email"] == "hello@example.org"
    assert result.primitives[0].identifiers == {"fedramp_id": "F1000000002"}
    newcomer = await call_adapter(adapter, "products.search", {"query": "newcomer"})
    (row,) = newcomer.data["products"]
    assert (row["impact_level"], row["small_business"], row["sales_email"]) == (None, None, None)
    assert row["assessor"] is None
    starter = await call_adapter(adapter, "products.search", {"query": "starter"})
    assert starter.data["products"][0]["certification_class"] == "Unknown"


async def test_an_impossible_date_is_flagged_not_reported(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.search", {"agency": "VA", "query": "servicenow"})
    (letter,) = result.data["products"][0]["matching_authorizations"]
    assert letter["latest_authorized_on"] is None
    assert "2926-12-06" in letter["date_warning"]


async def test_one_product_in_full(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.get", {"fedramp_id": "f1000000001"})
    product = result.data["product"]
    assert len(product["description"]) > 400
    assert [(x["agency"], x["as_of"]) for x in product["agency_authorizations"]] == [
        ("Centers for Disease Control and Prevention", "2026-12-24"),
        (HHS, "2026-12-24"),
        (VA, "2026-11-15"),
    ]
    assert "Some agency letters are only in that older file." in result.data["note"]
    assert product["agency_authorizations"][2]["expires_on"] == "2027-09-17"
    assert product["agencies_no_longer_active"] == ["Defense Information Systems Agency"]
    assert product["authorizations_without_agency_name"] == 1
    assert [(x["fedramp_id"], x["date"]) for x in product["status_history"]] == [
        ("F1000000001", "2016-01-05"),
        ("F1000000001", "2017-04-26"),
        ("F1000000001", "2026-07-22"),
        ("F1000000001", "2026-09-02"),
    ]
    assert product["services_covered"] == ["Single Sign-On"]
    assert product["uses_products"] == [
        {
            "fedramp_id": "F1000000003",
            "provider": "Amazon Web Services, Inc.",
            "product": "AWS US East/West",
            "status": "FedRAMP Certified",
        }
    ]
    assert product["used_by_products"] == []
    assert [item.id for item in result.primitives] == ["fedramp-marketplace:F1000000001"]


async def test_a_platform_lists_what_runs_on_it_and_a_reused_agency_id_is_not_trusted(
    settings: Settings,
) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.get", {"fedramp_id": "F1000000003"})
    product = result.data["product"]
    assert [x["fedramp_id"] for x in product["used_by_products"]] == ["F1000000001"]
    assert product["uses_products"] == []
    assert [x["agency"] for x in product["agency_authorizations"]] == [
        "Centers for Disease Control and Prevention"
    ]
    assert product["older_agency_names_not_matched"] == ["Naval Systems Sea Command"]


async def test_a_delisted_product_keeps_its_older_facts(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "products.get", {"fedramp_id": "F1000000006"})
    product = result.data["product"]
    assert product["status"] == "No Status Found (Delisted)"
    assert product["authorized_on"] is None
    assert product["in_latest_export"] is False
    assert product["sales_email"] == "older-sales@example.org"
    # The older file also has a Defense letter, but the product has since left the marketplace.
    assert [(x["agency"], x["as_of"]) for x in product["agency_authorizations"]] == [
        (VA, "2026-12-24")
    ]
    assert product["older_agency_names_not_matched"] == []


async def test_an_unknown_product_is_not_found(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    with pytest.raises(ResourceNotFound, match="FR0000000000"):
        await call_adapter(adapter, "products.get", {"fedramp_id": "FR0000000000"})


async def test_agencies_count_each_product_once_per_department(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    result = await call_adapter(adapter, "agencies.search", {"query": "Health and Human Services"})
    department, office = result.data["agencies"]
    assert department == {
        "agency_id": "22-005",
        "agency": HHS,
        "abbreviation": "HHS",
        "parent_agency": None,
        "product_count": 1,
        "expired_product_count": 0,
        "sub_agency_count": 1,
        "product_count_with_sub_agencies": 3,
        "products": ["Okta: Okta IDaaS Regulated Cloud"],
        "products_only_in_older_file": [],
        "products_in_review": [],
        "fedramp_contact_email": None,
        "website": "https://www.hhs.example.gov/",
        "omb_agency_code": None,
        "omb_bureau_code": None,
        "cfo_act_agency": None,
        "logo_url": None,
        "record_url": (
            "https://github.com/FedRAMP/marketplace-fedramp-gov-data/blob/main/fedramp-atos.json"
        ),
    }
    assert (office["parent_agency"], office["product_count"]) == (HHS, 3)
    assert office["expired_product_count"] == 1
    assert "past their expiry date" in result.data["note"]
    assert "only in an older" not in result.data["note"]
    assert [item.id for item in result.primitives] == [
        "fedramp-marketplace:agency:22-005",
        "fedramp-marketplace:agency:22-005-04",
    ]
    assert result.primitives[0].kind == "organization"


async def test_agencies_rank_page_and_skip_placeholders_and_delisted(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    first = await call_adapter(adapter, "agencies.search", {"limit": 3})
    counts = [
        (row["abbreviation"], row["product_count_with_sub_agencies"])
        for row in first.data["agencies"]
    ]
    assert counts == [("HHS", 3), ("CDC", 3), ("VA", 2)]
    assert first.data["agencies"][2]["products_only_in_older_file"] == [
        "Okta: Okta IDaaS Regulated Cloud"
    ]
    assert "only in an older FedRAMP file dated 2026-11-15" in first.data["note"]
    assert (first.data["total"], first.page.next_cursor) == (6, "3")
    last = await call_adapter(adapter, "agencies.search", {"limit": 3, "offset": 3})
    assert [row["product_count"] for row in last.data["agencies"]] == [0, 0, 0]
    assert last.page.next_cursor is None
    none = await call_adapter(adapter, "agencies.search", {"query": "Placeholder"})
    assert none.data["agencies"] == [] and "matches Placeholder" in none.data["note"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("products.search", {}),
        ("products.search", {"limit": 5}),
        ("products.search", {"query": "o"}),
        ("products.search", {"query": "x" * 121}),
        ("products.search", {"query": "okta", "limit": 101}),
        ("products.search", {"query": "okta", "offset": -1}),
        ("products.search", {"status": "approved"}),
        ("products.search", {"uei": "short"}),
        ("products.search", {"query": "okta", "url": "https://example.org"}),
        ("agencies.search", {"limit": 0}),
        ("assessors.search", {"query": "c"}),
        ("assessors.search", {"product_limit": -1}),
        ("assessors.search", {"limit": 101}),
        ("products.get", {"fedramp_id": "../secret"}),
        ("products.get", {}),
    ],
)
async def test_invalid_options(settings: Settings, capability: str, options: Any) -> None:
    adapter, seen = _adapter(settings)
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)
    assert not seen


@pytest.mark.parametrize("name", [LISTINGS, STATUSES, LETTERS, AGENCIES])
@pytest.mark.parametrize("status", [404, 500])
async def test_a_failed_file_is_an_error(settings: Settings, name: str, status: int) -> None:
    adapter, _ = _adapter(settings, missing=(status, name))
    with pytest.raises(UpstreamError, match=str(status)):
        await call_adapter(adapter, "products.search", {"query": "okta"})


async def test_without_the_older_file_only_its_facts_go_missing(settings: Settings) -> None:
    adapter, _ = _adapter(settings, missing=(404, OLDER))
    result = await call_adapter(adapter, "products.search", {"query": "okta"})
    (row,) = result.data["products"]
    assert (row["impact_level"], row["small_business"], row["agency_count"]) == (None, None, 2)
    assert "no longer serves the file with impact level" in result.data["note"]
    assert not any(url.endswith(OLDER) for url in result.source_urls)
    with pytest.raises(UpstreamError, match="certification_class"):
        await call_adapter(adapter, "products.search", {"impact_level": "high"})
    one = await call_adapter(adapter, "products.get", {"fedramp_id": "F1000000001"})
    assert one.data["product"]["uses_products"] is None


@pytest.mark.parametrize("status", [403, 500])
async def test_a_broken_older_file_leaves_the_daily_ones(settings: Settings, status: int) -> None:
    """X5: the products of the daily files stay, and no file is said to have ended."""
    adapter, _ = _adapter(settings, missing=(status, OLDER))
    result = await call_adapter(adapter, "products.search", {"query": "okta"})
    (row,) = result.data["products"]
    assert row["impact_level"] is None and row["agency_count"] == 2
    assert "This call could not read the file with impact level" in result.data["note"]
    assert "no longer serves" not in result.data["note"] and str(status) in result.data["note"]
    # A product that no daily file names can be in the older one, so it is not said to be missing.
    with pytest.raises(UpstreamError, match="could not read the older file"):
        await call_adapter(adapter, "products.get", {"fedramp_id": "FR9999999999"})


@pytest.mark.parametrize(
    ("name", "column"),
    [
        (LISTINGS, "ZD_frid_retro"),
        (LISTINGS, "providerName"),
        (LISTINGS, "serviceType"),
        (LISTINGS, "contactEmail"),
        (STATUSES, "to_status"),
        (LETTERS, "is_active"),
        (AGENCIES, "abbreviation"),
        (AGENCIES, "export_timestamp"),
        (LETTERS, "atos"),
    ],
)
async def test_a_renamed_column_is_named(settings: Settings, name: str, column: str) -> None:
    files = copy.deepcopy(_files())
    files[name] = json.loads(json.dumps(files[name]).replace(f'"{column}"', '"renamed"'))
    adapter, _ = _adapter(settings, files)
    with pytest.raises(UpstreamError, match=column) as caught:
        await call_adapter(adapter, "products.search", {"query": "okta"})
    assert name in caught.value.message


@pytest.mark.parametrize("column", ["impact_level", "ato_date"])
async def test_a_renamed_column_of_the_older_file_is_named(settings: Settings, column: str) -> None:
    files = copy.deepcopy(_files())
    files[OLDER] = json.loads(json.dumps(files[OLDER]).replace(f'"{column}"', '"renamed"'))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"query": "okta"})
    assert result.data["products"] and column in result.data["note"]


async def test_renamed_statuses_do_not_look_like_an_empty_market(settings: Settings) -> None:
    files = json.loads(json.dumps(_files()).replace("FedRAMP Certified", "FedRAMP Approved"))
    adapter, _ = _adapter(settings, files)
    with pytest.raises(UpstreamError, match="status names"):
        await call_adapter(adapter, "products.search", {"status": "authorized"})


async def test_an_unknown_status_is_mentioned(settings: Settings) -> None:
    files = _files()
    _add(files, STATUSES, _change("FR2700000004", "Paused", "2026-12-10"))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"status": "authorized"})
    assert result.data["total"] == 3
    assert "does not know: Paused" in result.data["note"]
    shown = await call_adapter(adapter, "products.search", {"query": "newcomer"})
    assert shown.data["products"][0]["status"] == "Paused"


def test_descriptor(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert ids == {"products.search", "products.get", "agencies.search", "assessors.search"}
    assert adapter.primitive_capabilities() == ids
    assert adapter.descriptor.homepage == "https://marketplace.fedramp.gov/"


def _upgraded() -> Files:
    """Okta moves to a new ID and FedRAMP retires the old one."""
    files = json.loads(json.dumps(_files()).replace("F1000000001", "F1000000001A"))
    _add(
        files,
        STATUSES,
        _change("F1000000001", "FedRAMP Certified", "2014-02-02"),
        _change("F1000000001", "No Status Found (Delisted)", "2017-04-26"),
    )
    old = _older("F1000000001", "Okta", "Okta IDaaS", "Moderate", "No")
    old["leveraged_systems"] = [{"id": "F1000000002"}, {"id": "F1000000007"}]
    files[OLDER]["data"]["Products"].append(old)
    return files


async def test_a_new_id_carries_on_from_the_retired_one(settings: Settings) -> None:
    files = _upgraded()
    _add(
        files,
        LETTERS,
        _letter("F1000000001", "22-016", "2015-01-01"),
        # The new ID already has a record for these two agencies, so it wins.
        _letter("F1000000001", "22-005", "2014-01-01"),
        _letter("F1000000001", "22-016-01", "2014-01-01"),
    )
    product = await _get(settings, "F1000000001A", files)
    assert (product["authorized_on"], product["earlier_fedramp_id"]) == (
        "2017-04-26",
        "F1000000001",
    )
    assert "authorized_on covers only the new ID" in product["note"]
    assert "a related ID" not in product["note"]
    assert [(x["fedramp_id"], x["date"]) for x in product["status_history"]][:3] == [
        ("F1000000001", "2014-02-02"),
        ("F1000000001", "2017-04-26"),
        ("F1000000001A", "2016-01-05"),
    ]
    letters = {x["agency"]: x["first_authorized_on"] for x in product["agency_authorizations"]}
    assert letters[DOD] == "2015-01-01"
    assert letters[HHS] == "2018-02-01"
    assert product["agencies_no_longer_active"] == ["Defense Information Systems Agency"]
    assert [x["fedramp_id"] for x in product["used_by_products"]] == ["F1000000007", "F1000000002"]


async def test_a_retired_id_points_to_the_new_one(settings: Settings) -> None:
    product = await _get(settings, "F1000000001", _upgraded())
    assert product["replaced_by_fedramp_id"] == "F1000000001A"
    assert "Look up replaced_by_fedramp_id" in product["note"]
    assert (product["uses_products"], product["used_by_products"]) == (None, None)
    assert product["agency_count"] == 0


@pytest.mark.parametrize("active", [True, False])
async def test_an_older_letter_is_not_added_when_a_related_id_has_one(
    settings: Settings, active: bool
) -> None:
    files = _files()
    _add(files, LISTINGS, _listing("F1000000003A", "Amazon Web Services, Inc.", "AWS US East/West"))
    _add(files, STATUSES, _change("F1000000003A", "FedRAMP Certified", "2026-08-06"))
    _add(files, LETTERS, _letter("F1000000003", "22-036", "2021-01-01", active=active))
    files[OLDER]["data"]["ReuseMapping"] += [
        _mapping("F1000000003A", "22-036", VA, "", "2021-01-01", ""),
        _mapping("F1000000003A", "22-016", DOD, "", "2021-01-01", ""),
    ]
    product = await _get(settings, "F1000000003A", files)
    assert [x["agency"] for x in product["agency_authorizations"]] == [DOD]
    assert "FedRAMP also lists F1000000003, a related ID" in product["note"]
    assert product["earlier_fedramp_id"] is None


async def test_older_agency_names_are_matched_by_id_only_when_the_name_agrees(
    settings: Settings,
) -> None:
    files = _files()
    _add(files, AGENCIES, _agency("22-036-02", VA, "Office of Sample Student Aid", "SSAO"))
    renamed = _mapping("FR2700000004", "22-036-02", VA, "Sample Student Aid", "2026-01-01", "")
    # Rows for a first letter keep the office's ID in agency_id.
    renamed["agency_id"] = renamed.pop("sub_id")
    program = _mapping("FR2700000004", "22-092", "FedRAMP Program", "", "2026-01-01", "")
    # This name shares only common words with the office that has the ID today.
    reused = _mapping("FR2700000004", "22-016-50", DOD, "Defense Media Agency", "2026-01-01", "")
    files[OLDER]["data"]["AtoMapping"] += [renamed, program]
    files[OLDER]["data"]["ReuseMapping"].append(reused)
    product = await _get(settings, "FR2700000004", files)
    assert [x["agency"] for x in product["agency_authorizations"]] == [
        "Office of Sample Student Aid"
    ]
    assert product["older_agency_names_not_matched"] == ["Defense Media Agency"]


async def test_a_space_after_an_older_id_does_not_lose_the_letter(settings: Settings) -> None:
    files = _files()
    files[OLDER]["data"]["ReuseMapping"].append(
        _mapping("FR2700000004 ", "22-036", VA, "", "2026-01-01", "")
    )
    product = await _get(settings, "FR2700000004", files)
    assert [x["agency"] for x in product["agency_authorizations"]] == [VA]


async def test_links_are_null_when_the_older_file_lacks_the_product(settings: Settings) -> None:
    product = await _get(settings, "FR2700000004")
    assert (product["uses_products"], product["used_by_products"]) == (None, None)


async def test_a_link_to_an_unlisted_product_is_skipped(settings: Settings) -> None:
    files = _files()
    files[OLDER]["data"]["Products"][2]["leveraged_systems"].append({"id": "F1000000099"})
    product = await _get(settings, "F1000000003", files)
    assert [x["fedramp_id"] for x in product["used_by_products"]] == ["F1000000001"]


@pytest.mark.parametrize("listed_as", [DOD, "Department of War"])
@pytest.mark.parametrize("asked", ["Department of War", "DoW", "Department of Defense", "DOD"])
async def test_both_names_of_the_defense_department_work(
    settings: Settings, listed_as: str, asked: str
) -> None:
    files = json.loads(json.dumps(_files()).replace(DOD, listed_as))
    _add(
        files,
        AGENCIES,
        _agency("22-016-26", listed_as, "U.S. Naval War College", "USNWC"),
        _agency("22-075", "Defense Nuclear Facilities Safety Board", "", "DNFSB"),
    )
    _add(
        files,
        LETTERS,
        _letter("F1000000002", "22-016-01", "2024-01-01"),
        _letter("F1000000003", "22-075", "2024-01-01"),
    )
    assert await _search(settings, files, agency=asked) == ["F1000000002"]
    adapter, _ = _adapter(settings, files)
    rows = (await call_adapter(adapter, "agencies.search", {"query": asked})).data["agencies"]
    assert {"DISA", "USNWC", "DCMA"} <= {row["abbreviation"] for row in rows}


async def test_a_department_name_leaves_out_agencies_that_share_a_word(settings: Settings) -> None:
    files = _files()
    _add(files, AGENCIES, _agency("22-040", "National Veterans Affairs Board", "", "NVAB"))
    _add(files, LETTERS, _letter("F1000000003", "22-040", "2024-01-01"))
    assert await _search(settings, files, agency="Veterans Affairs") == [
        "F1000000001",
        "F1000000002",
    ]
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"agency": "Veterans"})
    assert result.data["total"] == 3
    note = "Veterans matched Department of Veterans Affairs, National Veterans Affairs Board."
    assert note in result.data["note"]


async def test_an_office_without_its_parents_id_still_belongs_to_the_department(
    settings: Settings,
) -> None:
    files = _files()
    # The parent ID on this row is the office's own.
    _add(files, AGENCIES, _agency("22-096", DOD, "National Guard Bureau", "NGB"))
    _add(files, LETTERS, _letter("F1000000003", "22-096", "2024-01-01"))
    assert await _search(settings, files, agency="DOD") == ["F1000000003"]
    adapter, _ = _adapter(settings, files)
    rows = (await call_adapter(adapter, "agencies.search", {"query": "DOD"})).data["agencies"]
    assert (rows[0]["agency"], rows[0]["product_count_with_sub_agencies"]) == (DOD, 1)


async def test_an_office_is_shown_with_its_department(settings: Settings) -> None:
    files = _files()
    _add(files, AGENCIES, _agency("22-036-01", VA, "Office of Inspector General", "VA-OIG"))
    _add(files, LETTERS, _letter("F1000000003", "22-036-01", "2024-01-01"))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"query": "aws"})
    assert f"{VA}: Office of Inspector General" in result.data["products"][0]["agencies"]
    found = await call_adapter(adapter, "agencies.search", {"query": "VA-OIG"})
    assert found.primitives[0].title == f"{VA}: Office of Inspector General"


async def test_expired_letters_are_mentioned_only_when_shown(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    okta = await call_adapter(adapter, "products.search", {"query": "okta"})
    cloud = await call_adapter(adapter, "products.search", {"query": "aws"})
    assert "past their expiry date" in okta.data["note"]
    assert "past their expiry date" not in cloud.data["note"]
    assert "only in that older file" not in cloud.data["note"]
    assert cloud.data["products"][0]["expired_agency_count"] == 0


async def test_ids_without_a_name_are_returned(settings: Settings) -> None:
    files = _files()
    _add(files, STATUSES, _change("F1000000009", "No Status Found (Delisted)", "2020-01-01"))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"status": "delisted"})
    assert result.data["total"] == 2
    assert "give some IDs a status but no product name" in result.data["note"]
    row = next(r for r in result.data["products"] if r["fedramp_id"] == "F1000000009")
    assert (row["product"], row["provider"], row["status_since"]) == (None, None, "2020-01-01")
    assert {item.name for item in result.primitives} == {"Gone Cloud", "FedRAMP ID F1000000009"}


async def test_an_older_product_without_a_status_record_is_returned(settings: Settings) -> None:
    product = await _get(settings, "F1000000007")
    assert (product["provider"], product["status"]) == ("Orphan", None)
    assert product["in_latest_export"] is False
    assert product["older_file"]["status"] == "FedRAMP Authorized"
    assert "A product with no status is only in that file" in product["note"]


async def test_a_level_from_before_a_new_grade_is_not_reported(settings: Settings) -> None:
    files = _files()
    _add(
        files,
        STATUSES,
        _change("F1000000002", "FedRAMP Certified", "2026-11-16", "Class D"),
        _change("F1000000003", "FedRAMP Certified", "2026-11-16"),
    )
    regraded = await _get(settings, "F1000000002", files)
    assert (regraded["impact_level"], regraded["impact_level_before_new_class"]) == (None, "High")
    assert "impact_level_before_new_class has the older value" in regraded["note"]
    assert (await _get(settings, "F1000000003", files))["impact_level"] == "Moderate"


async def test_a_day_is_the_day_in_washington(settings: Settings) -> None:
    files = _files()
    late = _change("FR2700000005", "FedRAMP Ready", "2026-12-04")
    late["transition_date"] = "2026-12-04T01:11:20.000Z"
    _add(files, STATUSES, late)
    assert (await _get(settings, "FR2700000005", files))["status_since"] == "2026-12-03"


async def test_the_last_recorded_change_of_a_day_wins(settings: Settings) -> None:
    files = _files()
    first = _change("FR2700000005", "FedRAMP Ready", "2026-12-04")
    second = _change("FR2700000005", "FedRAMP In Process", "2026-12-04")
    second["recorded_date"] = "2026-12-05T18:00:00.000Z"
    _add(files, STATUSES, second, first)
    assert (await _get(settings, "FR2700000005", files))["status"] == "FedRAMP In Process"


async def test_the_oldest_export_date_is_reported(settings: Settings) -> None:
    files = _files()
    files[LETTERS]["metadata"]["export_timestamp"] = "2026-12-20T05:03:12.088Z"
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "products.search", {"query": "okta"})
    assert result.data["exported_on"] == "2026-12-20"


@pytest.mark.parametrize("name", [LISTINGS, STATUSES, LETTERS, AGENCIES])
async def test_a_file_with_missing_rows_is_an_error(settings: Settings, name: str) -> None:
    files = _files()
    files[name]["metadata"]["total_entries"] += 1
    adapter, _ = _adapter(settings, files)
    with pytest.raises(UpstreamError, match=f"{name} has"):
        await call_adapter(adapter, "products.search", {"query": "okta"})


@pytest.mark.parametrize(
    ("column", "change"),
    [
        ("product_id", lambda value: value.lower()),
        ("agency_id", lambda value: value.replace("-", "")),
        ("is_active", lambda value: str(value).lower()),
    ],
)
async def test_letters_that_no_longer_join_are_an_error(
    settings: Settings, column: str, change: Any
) -> None:
    files = _files()
    for row in files[LETTERS]["data"]["atos"]:
        row[column] = change(row[column])
    adapter, _ = _adapter(settings, files)
    with pytest.raises(UpstreamError, match="Most active letters no longer match"):
        await call_adapter(adapter, "products.search", {"agency": "VA"})


def test_summaries_do_not_claim_use(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    text = " ".join(c.summary for c in adapter.descriptor.capabilities)
    assert "have authorized" in text
    assert " use " not in text and " uses" not in text


@pytest.mark.parametrize(
    ("letters", "expires_on", "expired"),
    [
        # The newer letter ends first.
        ([("2024-12-04", "2027-12-04"), ("2025-12-01", "2026-12-01")], "2027-12-04", False),
        ([("2024-12-04", "2026-10-04"), ("2025-12-01", "2026-12-01")], "2026-12-01", True),
        ([("2020-01-01", ""), ("2023-01-01", "2026-01-01")], "2026-01-01", False),
        ([("2020-01-01", "2023-01-01"), ("2024-01-01", "")], "2023-01-01", False),
        ([("2020-01-01", "")], None, False),
    ],
)
async def test_an_agency_is_expired_only_when_all_its_letters_are(
    settings: Settings,
    letters: list[tuple[str, str]],
    expires_on: str | None,
    expired: bool,
) -> None:
    files = _files()
    _add(files, LETTERS, *(_letter("FR2700000004", "22-016", day, end) for day, end in letters))
    product = await _get(settings, "FR2700000004", files)
    (row,) = product["agency_authorizations"]
    assert (row["expires_on"], row["expired"]) == (expires_on, expired)
    assert (row["first_authorized_on"], row["latest_authorized_on"]) == (
        letters[0][0],
        letters[-1][0],
    )
    assert product["expired_agency_count"] == int(expired)
    undated = any(not end for _, end in letters)
    assert ("no expiry date counts as not expired" in product["note"]) is undated
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "agencies.search", {"query": "Department of Defense"})
    assert result.data["agencies"][0]["expired_product_count"] == int(expired)


async def test_descriptions_and_service_names_come_back_as_published(settings: Settings) -> None:
    pasted = (
        "Care for all &amp; more.  <br>\n\n### Certification Package Metadata [CPO]\n"
        "- **Accountable Official:** Pat Placeholder, CEO (pat@example.org)\n"
        "Call (202) 555-0100.\n " + "word " * 100
    )
    files = _files()
    row = _listing(
        "FR2700000008",
        "Pasted",
        "Pasted App",
        description=pasted,
        services=[{"serviceName": "Help from pat@example.org"}],
    )
    row["contactInformation"] = [{"contactType": "Sales"}]
    _add(files, LISTINGS, row)
    adapter, _ = _adapter(settings, files)
    found = await call_adapter(adapter, "products.search", {"query": "pasted"})
    one = await call_adapter(adapter, "products.get", {"fedramp_id": "FR2700000008"})
    short = found.data["products"][0]
    assert short["description_cut"] is True
    assert pasted.startswith(short["description"].removesuffix("..."))
    assert one.data["product"]["description"] == pasted
    assert "Long descriptions are cut" not in one.data["note"]
    assert one.data["product"]["services_covered"] == ["Help from pat@example.org"]
    for product in (short, one.data["product"]):
        assert product["names_label"] == "Names in this record may be people."
    for result in (found, one):
        assert result.primitives[0].description == pasted


async def test_the_rest_of_the_listing_is_returned(settings: Settings) -> None:
    files = _files()
    row = files[LISTINGS]["data"]["frc-cso-pkg"][0]
    trust = {"url": "https://trust.example.org", "authenticationRequired": True}
    tools = {"nonCertified": [{"name": "Sample Tool", "provider": "Sample Inc."}]}
    row["serviceIdentification"] |= {"serviceAcronym": "OIRC", "logo": "https://example.org/l.png"}
    row["serviceProperties"] |= {
        "trustCenter": trust,
        "nextOngoingCertificationReportDate": "2027-01-06",
    }
    row["assessor"]["assessorID"] = "42"
    row |= {"thirdPartyInformationResources": tools, "advisors": [{"name": "Sample Advice"}]}
    row["quarterlyReview"] = {"date": "2027-02-01"}
    old = files[OLDER]["data"]["Products"][0]
    old |= {"annual_assessment": "09/30", "ready_date": "No FRR Date", "fedramp_msg": "N/A"}
    files[OLDER]["data"]["Assessors"] = [
        {
            "id": 42,
            "name": "Coalfire",
            "poc": "Pat Placeholder",
            "email": "audit@example.org",
            "address": "1 Sample Street",
            "accredited_since": "2013-10-21T20:00:00.000Z",
            "clients": [{"id": "F1000000001"}],
        }
    ]
    product = await _get(settings, "F1000000001", files)
    assert (product["package_id"], product["acronym"]) == ("TBD", "OIRC")
    assert product["logo_url"] == "https://example.org/l.png"
    assert (product["trust_center"], product["next_report_due"]) == (trust, "2027-01-06")
    assert product["third_party_services"] == tools
    assert product["advisors"] == [{"name": "Sample Advice"}]
    assert product["assessor_profile"] == {
        "id": 42,
        "name": "Coalfire",
        "accredited_since": "2013-10-21T20:00:00.000Z",
        "contact": {
            "purpose": "Assessor",
            "name": "Pat Placeholder",
            "email": "audit@example.org",
            "address": "1 Sample Street",
        },
    }
    assert product["older_file"] == {
        "status": "FedRAMP Authorized",
        "impact_level": "Moderate",
        "annual_assessment": "09/30",
        "ready_date": "No FRR Date",
        "fedramp_msg": "N/A",
    }
    assert "quarterlyReview" in product["listing_sections"]
    assert "Set full_record to true" in product["note"]
    assert "published_rows" not in product


async def test_the_full_record_holds_every_published_row(settings: Settings) -> None:
    files = _files()
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(
        adapter, "products.get", {"fedramp_id": "F1000000001", "full_record": True}
    )

    def rows(name: str, table: str, column: str) -> list[dict[str, Any]]:
        return [r for r in files[name]["data"][table] if r[column] == "F1000000001"]

    assert result.data["product"]["published_rows"] == {
        LISTINGS: rows(LISTINGS, "frc-cso-pkg", "ZD_frid_retro"),
        STATUSES: rows(STATUSES, "certprocessstatuschangelog", "product_id"),
        LETTERS: rows(LETTERS, "atos", "product_id"),
        f"{OLDER} Products": rows(OLDER, "Products", "id"),
        f"{OLDER} AtoMapping": [],
        f"{OLDER} ReuseMapping": rows(OLDER, "ReuseMapping", "id"),
    }
    assert "published_rows" not in result.primitives[0].attributes
    assert "Set full_record" not in result.data["note"]


async def test_an_agency_keeps_its_contact_and_products_in_review(settings: Settings) -> None:
    files = _files()
    review = {"id": "F1000000002", "csp": "ServiceNow", "cso": "Gov Cloud", "status": "In Review"}
    files[OLDER]["data"]["Agencies"] = [
        {"id": "22-036", "parent": VA, "sub": "", "email": "pat@example.org", "procs": [review]},
        # Today's list gives this ID to another office.
        {
            "id": "22-016-50",
            "parent": DOD,
            "sub": "Naval Systems Sea Command",
            "email": "sea@example.org",
        },
    ]
    for row in files[AGENCIES]["data"]["agencies"]:
        row |= {"omb_agency_code": "029", "omb_bureau_code": "N/A", "is_cfo_act_agency": True}
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "agencies.search", {"query": "VA"})
    (agency,) = result.data["agencies"]
    assert agency["fedramp_contact_email"] == "pat@example.org"
    assert agency["fedramp_contact_label"] == "May be a person's mailbox."
    assert agency["products_in_review"] == [
        {
            "fedramp_id": "F1000000002",
            "provider": "ServiceNow",
            "product": "Gov Cloud",
            "stage": "In Review",
        }
    ]
    assert (agency["omb_agency_code"], agency["omb_bureau_code"]) == ("029", "N/A")
    assert agency["cfo_act_agency"] is True
    assert "come from the older file dated 2026-11-15" in result.data["note"]
    other = await call_adapter(adapter, "agencies.search", {"query": "DCMA"})
    assert other.data["agencies"][0]["fedramp_contact_email"] is None
    assert "fedramp_contact_label" not in other.data["agencies"][0]


@pytest.mark.parametrize(
    ("parent", "sub", "asked"),
    [
        ("Treasury", "Comptroller of the Currency", "Office of the Comptroller of the Currency"),
        ("Treasury", "Fiscal Service", "Bureau of the Fiscal Service"),
        ("Federal Reserve System", "", "Board of Governors of the Federal Reserve System"),
        ("Federal Reserve System", "", "Federal Reserve Board"),
        ("Corporation for National and Community Service", "", "AmeriCorps"),
    ],
)
async def test_an_official_name_finds_an_agency_listed_under_a_shorter_one(
    settings: Settings, parent: str, sub: str, asked: str
) -> None:
    files = _files()
    _add(files, AGENCIES, _agency("22-067", parent, sub, ""))
    _add(files, LETTERS, _letter("F1000000003", "22-067", "2024-01-01"))
    assert await _search(settings, files, agency=asked) == ["F1000000003"]
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "agencies.search", {"query": asked})
    assert [row["agency"] for row in result.data["agencies"]] == [sub or parent]


async def test_an_unknown_agency_note_suggests_a_shorter_name(settings: Settings) -> None:
    adapter, _ = _adapter(settings)
    for capability, options in (
        ("products.search", {"agency": "Narnia"}),
        ("agencies.search", {"query": "Narnia"}),
    ):
        result = await call_adapter(adapter, capability, options)
        assert "Try a shorter name or the abbreviation." in result.data["note"]


async def test_a_web_address_also_finds_the_vendor_by_name(settings: Settings) -> None:
    files = _files()
    _add(
        files,
        LISTINGS,
        _listing("FR2700000008", "Okta Labs", "Side App", website="https://side.example.org"),
        _listing("FR2700000009", "Not Okta", "Other App", website="https://other.example.org"),
    )
    adapter, _ = _adapter(settings, files)

    async def ask(query: str) -> tuple[list[str], str]:
        result = await call_adapter(adapter, "products.search", {"query": query})
        return [row["fedramp_id"] for row in result.data["products"]], result.data["note"]

    by_name = "Some match it only by name"
    ids, note = await ask("okta.com")
    assert ids == ["F1000000001", "FR2700000008"] and by_name in note
    ids, note = await ask("https://www.service-now.us/start")
    assert ids == ["F1000000002"] and by_name in note
    ids, note = await ask("side.example.org")
    assert ids == ["FR2700000008"] and by_name not in note
    ids, note = await ask("okta")
    assert "FR2700000009" in ids and by_name not in note
    ids, note = await ask("cloud.com")
    assert ids == [] and "Search by the vendor's name." in note


def _firm(key: int, name: str, *clients: str, **changes: Any) -> dict[str, Any]:
    return {
        "id": key,
        "name": name,
        "csp": name,
        "logo": "https://example.org/firm.png",
        "products_assessing": 9,
        "accredited_since": "2015-07-17T20:00:00.000Z",
        "poc": "Pat Placeholder",
        "email": f"audit@firm{key}.example.org\r",
        "founded": 2001,
        "address": "1 Sample Street",
        "desc": "Audits clouds.",
        "services": "Gap reviews.",
        "csps": "* Sample Inc",
        "frameworks": "* SOC 2",
        "clients": [{"id": client} for client in clients],
        "filter_classes": "filter-products-assessing-1",
    } | changes


def _firms() -> Files:
    """Okta names Coalfire today. The older file also ties ServiceNow and a delisted product."""
    files = _files()
    files[OLDER]["data"]["Assessors"] = [
        _firm(41, "Unused Audits LLC"),
        _firm(42, "Coalfire Systems, Inc.", "F1000000001", "F1000000002", "F1000000006"),
        _firm(43, "Second-Look"),
        _firm(100000, "Not a recognized firm", accredited_since="N/A", founded="N/A"),
    ]
    rows = files[LISTINGS]["data"]["frc-cso-pkg"]
    rows[1]["assessor"] = {"name": "Second Look Security", "assessorID": "43"}
    # The name is right and the ID belongs to the placeholder.
    rows[2]["assessor"] = {"name": "Second-Look", "assessorID": "100000"}
    rows[3]["assessor"] = {"name": "Coalfire and Friends", "assessorID": "000000"}
    return files


async def _find_firms(
    settings: Settings, files: Files | None = None, **options: Any
) -> dict[str, Any]:
    adapter, _ = _adapter(settings, files or _firms())
    result = await call_adapter(adapter, "assessors.search", options)
    return {**result.data, "primitives": result.primitives, "page": result.page}


async def test_an_audit_firm_field_by_field(settings: Settings) -> None:
    found = await _find_firms(settings, query="coalfire")
    (firm,) = found["assessors"]
    assert firm == {
        "assessor_id": "42",
        "assessor": "Coalfire Systems, Inc.",
        "other_names_in_listings": [],
        "contact_name": "Pat Placeholder",
        "contact_email": "audit@firm42.example.org",
        "contact_label": "May be a person's name and mailbox.",
        "address": "1 Sample Street",
        "accredited_since": "2015-07-17",
        "founded": 2001,
        "description": "Audits clouds.",
        "consulting_services": "Gap reviews.",
        "consulting_clients": "* Sample Inc",
        "other_frameworks": "* SOC 2",
        "logo_url": "https://example.org/firm.png",
        "products_assessing": 9,
        "product_count": 3,
        "current_product_count": 1,
        "products": [
            {
                "fedramp_id": "F1000000001",
                "provider": "Okta",
                "product": "Okta IDaaS Regulated Cloud",
                "status": "FedRAMP Certified",
                "named_in": "daily listing",
            },
            {
                "fedramp_id": "F1000000006",
                "provider": "Gone Corp",
                "product": "Gone Cloud",
                "status": "No Status Found (Delisted)",
                "named_in": "older file",
            },
            {
                "fedramp_id": "F1000000002",
                "provider": "ServiceNow",
                "product": "Government Community Cloud",
                "status": "FedRAMP Certified",
                "named_in": "older file",
                "assessor_now": "Second-Look",
            },
        ],
        "record_url": (
            "https://github.com/FedRAMP/marketplace-fedramp-gov-data/blob/main/data.json"
        ),
    }
    (item,) = found["primitives"]
    assert (item.kind, item.name) == ("organization", "Coalfire Systems, Inc.")
    assert item.identifiers == {"fedramp_assessor_id": "42"}
    assert "older FedRAMP file dated 2026-11-15" in found["note"]
    assert "no website or phone number" in found["note"]
    assert "Raise product_limit" not in found["note"]


async def test_a_product_that_matches_no_firm_is_listed_apart(settings: Settings) -> None:
    found = await _find_firms(settings, query="coalfire")
    assert found["products_with_other_assessor_names"] == [
        {
            "fedramp_id": "FR2700000004",
            "provider": "Newcomer",
            "product": "Newcomer Cloud",
            "status": "FedRAMP Certified",
            "assessor": "Coalfire and Friends",
        }
    ]
    assert "match no firm in FedRAMP's list" in found["note"]
    other = await _find_firms(settings, query="unused")
    assert other["products_with_other_assessor_names"] == []
    assert "match no firm" not in other["note"]


async def test_every_firm_is_ranked_with_the_unused_ones(settings: Settings) -> None:
    found = await _find_firms(settings)
    assert [(f["assessor"], f["product_count"]) for f in found["assessors"]] == [
        ("Coalfire Systems, Inc.", 3),
        ("Second-Look", 2),
        ("Not a recognized firm", 0),
        ("Unused Audits LLC", 0),
    ]
    labelled = [f["assessor"] for f in found["assessors"] if "row_label" in f]
    assert labelled == ["Not a recognized firm"]
    page = await _find_firms(settings, limit=1, offset=1, product_limit=1)
    assert [f["assessor"] for f in page["assessors"]] == ["Second-Look"]
    assert (page["page"].total, page["page"].next_cursor) == (4, "2")
    assert (page["assessors"][0]["product_count"], len(page["assessors"][0]["products"])) == (2, 1)
    assert "Raise product_limit" in page["note"]


@pytest.mark.parametrize(
    ("query", "ids"),
    [
        ("https://www.firm43.example.org/about", ["43"]),
        ("irm43.example.org", []),
        ("secondlook", ["43"]),
        ("Unused Audits, Inc.", ["41"]),
        ("Unused and Audits LLP", ["41"]),
        ("nobody", []),
    ],
)
async def test_firms_are_found_by_name_or_email_domain(
    settings: Settings, query: str, ids: list[str]
) -> None:
    found = await _find_firms(settings, query=query)
    assert [f["assessor_id"] for f in found["assessors"]] == ids
    assert ("No audit firm in FedRAMP's list fits" in found["note"]) is (not ids)


async def test_a_web_address_also_finds_a_firm_by_name(settings: Settings) -> None:
    by_name = "Some match it only by name"
    found = await _find_firms(settings, query="https://www.coalfire.com/federal")
    assert [f["assessor_id"] for f in found["assessors"]] == ["42"]
    others = found["products_with_other_assessor_names"]
    assert [p["fedramp_id"] for p in others] == ["FR2700000004"]
    assert by_name in found["note"]
    assert by_name not in (await _find_firms(settings, query="firm42.example.org"))["note"]
    assert by_name not in (await _find_firms(settings, query="coalfire"))["note"]
    assert (await _find_firms(settings, query="fire.com"))["assessors"] == []


async def test_a_firm_is_found_by_the_name_a_listing_uses(settings: Settings) -> None:
    files = _firms()
    listings = files[LISTINGS]["data"]["frc-cso-pkg"]
    listings[1]["assessor"] = {"name": "SLS ", "assessorID": "43"}
    (firm,) = (await _find_firms(settings, files, query="SLS"))["assessors"]
    assert (firm["assessor"], firm["other_names_in_listings"]) == ("Second-Look", ["SLS"])


async def test_a_product_shows_the_firm_its_listing_names(settings: Settings) -> None:
    named = await _get(settings, "F1000000003", _firms())
    assert named["assessor_profile"]["name"] == named["assessor"] == "Second-Look"
    joined = await _get(settings, "F1000000002", _firms())
    assert joined["assessor"] == "Second Look Security"
    assert joined["assessor_profile"]["name"] == "Second-Look"


async def test_an_upgraded_product_counts_once_for_its_firm(settings: Settings) -> None:
    files = _upgraded()
    files[OLDER]["data"]["Assessors"] = [
        _firm(42, "Coalfire Systems, Inc.", "F1000000001", "F1000000001A")
    ]
    (firm,) = (await _find_firms(settings, files))["assessors"]
    assert [(p["fedramp_id"], p["named_in"]) for p in firm["products"]] == [
        ("F1000000001A", "daily listing")
    ]


async def test_changed_or_missing_firm_data_is_an_error(settings: Settings) -> None:
    files = json.loads(json.dumps(_firms()).replace('"poc"', '"renamed"'))
    with pytest.raises(UpstreamError, match="poc"):
        await _find_firms(settings, files)
    with pytest.raises(UpstreamError, match="accredited_since"):
        await _find_firms(settings, _files())
    adapter, _ = _adapter(settings, missing=(404, OLDER))
    with pytest.raises(UpstreamError, match="audit firms"):
        await call_adapter(adapter, "assessors.search", {})


async def test_a_letter_for_an_unnamed_product_is_shown_with_its_agency(settings: Settings) -> None:
    files = _files()
    letter = _letter("FR9999999999", "22-036", "2025-02-20", "2028-02-20")
    letter |= {"log_date": "2026-07-14T22:06:57.841Z", "log_reason": "Reuse Authorization"}
    _add(files, LETTERS, letter, _letter("FR9999999998", "22-036", "2019-02-13", active=False))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "agencies.search", {"query": "VA"})
    (agency,) = result.data["agencies"]
    assert agency["letters_for_unnamed_products"] == [
        {
            "fedramp_id": "FR9999999999",
            "active": True,
            "reuse": True,
            "authorized_on": "2025-02-20",
            "expires_on": "2028-02-20",
            "logged_on": "2026-07-14",
            "reason": "Reuse Authorization",
        },
        {
            "fedramp_id": "FR9999999998",
            "active": False,
            "reuse": True,
            "authorized_on": "2019-02-13",
            "expires_on": None,
            "logged_on": None,
            "reason": None,
        },
    ]
    label = agency["letters_for_unnamed_products_label"]
    assert "none of its files name the product" in label
    assert agency["product_count"] == 2
    other = await call_adapter(adapter, "agencies.search", {"query": "HHS"})
    assert all("letters_for_unnamed_products" not in row for row in other.data["agencies"])


@pytest.mark.parametrize(
    ("signed", "listed"),
    [("FR9999999999", "FR9999999999A"), ("FR9999999999A", "FR9999999999")],
)
async def test_a_letter_under_a_related_id_names_the_likely_product(
    settings: Settings, signed: str, listed: str
) -> None:
    files = _files()
    _add(files, LISTINGS, _listing(listed, "Meetings Inc", "Meetings for Government"))
    _add(files, LETTERS, _letter(signed, "22-036", "2025-02-20"))
    adapter, _ = _adapter(settings, files)
    result = await call_adapter(adapter, "agencies.search", {"query": "VA"})
    (agency,) = result.data["agencies"]
    (letter,) = agency["letters_for_unnamed_products"]
    assert (letter["fedramp_id"], letter["related_product"]) == (
        signed,
        {
            "fedramp_id": listed,
            "provider": "Meetings Inc",
            "product": "Meetings for Government",
        },
    )
    assert "likely the same product" in agency["letters_for_unnamed_products_label"]
    assert agency["product_count"] == 2

    product = await _get(settings, listed, files)
    (letter,) = product["letters_under_related_id"]
    assert (letter["agency"], letter["fedramp_id"], letter["active"]) == (VA, signed, True)
    assert "likely for this product" in product["letters_under_related_id_label"]
    assert product["agency_count"] == 0
    assert "letters_under_related_id" not in await _get(settings, "F1000000001", files)
    with pytest.raises(ResourceNotFound, match=f"Try the related ID {listed}$"):
        await _get(settings, signed, files)
