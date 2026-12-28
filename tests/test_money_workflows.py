from __future__ import annotations

import asyncio
import gzip
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

import pergamon.providers.nonapi as nonapi
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers.nonapi import (
    ConsolidatedScreeningAdapter,
    FemaFloodAdapter,
    FemaFloodOptions,
    FmcsaCarrierOptions,
    FmcsaSaferAdapter,
    NoaaStormEventsAdapter,
    ScreeningSearchOptions,
    StormEventOptions,
    TDLRLicenseOptions,
    TexasComptrollerAdapter,
    TexasComptrollerOptions,
    TexasTDLRAdapter,
)
from pergamon.providers.snapshots import clear_snapshot_cache

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance" / "money"))
from evaluate import _fixture, evaluate  # noqa: E402


def test_golden_set_has_money_workflows_and_passes_thresholds() -> None:
    report = asyncio.run(evaluate())
    assert report["golden_records"] >= 30
    assert report["matched_records"] == report["golden_records"]
    assert report["field_precision"] >= 0.95
    assert report["evidence_coverage"] == 1.0
    assert set(report["workflow_records"]) == {
        "growth-signals",
        "counterparty-risk",
        "property-risk",
    }
    assert report["workflow_records"]["growth-signals"] >= 2
    assert report["workflow_records"]["counterparty-risk"] >= 2
    assert report["workflow_records"]["property-risk"] >= 2
    assert report["misses"] == []


async def test_nonapi_sources_fail_honestly_and_reject_empty_filters() -> None:
    def empty_safer(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "safer.fmcsa.dot.gov"
        return httpx.Response(200, text="<html><body>No carrier found</body></html>")

    settings = Settings.model_construct()
    http = HttpGateway(settings, transport=httpx.MockTransport(empty_safer), resolve_dns=False)
    with pytest.raises(UpstreamError):
        await FmcsaSaferAdapter(http).execute(
            "carriers.get", FmcsaCarrierOptions(query="000000"), request_id="test"
        )
    await http.close()

    def no_flood(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "hazards.fema.gov"
        return httpx.Response(200, json={"features": []})

    http = HttpGateway(settings, transport=httpx.MockTransport(no_flood), resolve_dns=False)
    result = await FemaFloodAdapter(http).execute(
        "flood_zones.lookup",
        FemaFloodOptions(latitude=0.0, longitude=0.0),
        request_id="test",
    )
    await http.close()
    assert result.data["count"] == 0 and result.primitives == []

    def no_licenses(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.tdlr.texas.gov"
        return httpx.Response(200, text="License Data Search Results. 0 Records Found")

    http = HttpGateway(settings, transport=httpx.MockTransport(no_licenses), resolve_dns=False)
    result = await TexasTDLRAdapter(http).execute(
        "licenses.search",
        TDLRLicenseOptions(license_type="AIRREF", name="NoSuchCarrier", limit=5),
        request_id="test",
    )
    await http.close()
    assert result.data["count"] == 0 and result.data["total"] == 0 and result.primitives == []
    # An empty answer names who licenses the trades that are not here.
    assert "Department of State Health Services" in result.data["no_match"]


async def test_tdlr_takes_a_trade_in_words() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(parse_qs(request.content.decode())["tdlr_status"][0])
        return httpx.Response(200, text="License Data Search Results. 0 Records Found")

    http = HttpGateway(
        Settings.model_construct(), transport=httpx.MockTransport(handler), resolve_dns=False
    )
    adapter = TexasTDLRAdapter(http)
    for trade in ("electricians", "hvac", "Elevator Contractors", "towing"):
        await adapter.execute("licenses.search", TDLRLicenseOptions(trade=trade), request_id="test")
    assert seen == ["ELCTRC", "AIRREF", "ELECTR", "TOWOPR"]
    # Mold firms are in another system, and an empty list would say that there are none.
    for trade in ("asbestos", "mold", "mold remediation company", "auctioneers"):
        with pytest.raises(InvalidOptions):
            await adapter.execute(
                "licenses.search", TDLRLicenseOptions(trade=trade), request_id="test"
            )
    with pytest.raises(InvalidOptions, match="7358-krk7"):
        await adapter.execute(
            "licenses.search", TDLRLicenseOptions(license_type="AUCTNR"), request_id="test"
        )
    await http.close()


async def test_x1_a_texas_license_row_links_to_the_publisher() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_tdlr_html())

    http = HttpGateway(
        Settings(_env_file=None), transport=httpx.MockTransport(handler), resolve_dns=False
    )
    result = await TexasTDLRAdapter(http).execute(
        "licenses.search", TDLRLicenseOptions(license_type="AIRREF"), request_id="test"
    )
    await http.close()
    rows = result.data["licenses"]
    assert rows and all(
        row["detail_url"].startswith("https://www.tdlr.texas.gov/LicenseSearch/") for row in rows
    )
    assert [str(one.url) for one in result.primitives] == [row["detail_url"] for row in rows]


def test_tdlr_reads_the_total_above_the_first_page() -> None:
    row = (
        '<tr><td><a href="SearchResultDetail.asp?1=X">EC - 1</a></td><td>01/01/2027</td>'
        "<td>ACME ELECTRIC</td><td>WACO TX</td><td>76701</td><td>MCLENNAN</td><td></td></tr>"
    )
    text = f"License Data Search Results. 108 records retrieved, 1 to 25 of 108{row}"
    assert TexasTDLRAdapter._rows(text)[1] == 108
    text = f"19,058 records found, 10000 records retrieved, 1 to 25 of 10000{row}"
    assert TexasTDLRAdapter._rows(text)[1] == 19058


async def test_texas_names_are_asked_in_every_usual_spelling() -> None:
    """Both Texas sources match letters exactly, so BROS. never found BROTHERS."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params["name"]
        asked.append(name)
        if name == "MADE UP BROTHERS PLUMBING":
            rows = [{"name": name + " INC", "taxpayerId": "32000000001"}]
            return httpx.Response(200, json={"success": True, "data": rows, "count": 1})
        if name == "MADE UP BROS PLUMBING":
            return httpx.Response(413, json={"success": False, "error": "Too many."})
        return httpx.Response(200, json={"success": True, "data": [], "count": 0})

    http = HttpGateway(
        Settings.model_construct(), transport=httpx.MockTransport(handler), resolve_dns=False
    )
    result = await TexasComptrollerAdapter(http).execute(
        "account_status.search",
        TexasComptrollerOptions(name="Made Up Bros. Plumbing"),
        request_id="test",
    )
    await http.close()
    assert asked[0] == "Made Up Bros. Plumbing"
    assert [row["name_match"] for row in result.data["organizations"]] == [
        "same_but_ending_or_short_form"
    ]
    assert result.data["names_too_common"] == ["MADE UP BROS PLUMBING"]


async def test_comptroller_413_returns_actionable_refinement_error() -> None:
    def too_broad(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "comptroller.texas.gov"
        return httpx.Response(
            413,
            json={
                "success": False,
                "error": "Search will return 296 entries. Please refine search by Entity Name.",
            },
        )

    settings = Settings.model_construct()
    http = HttpGateway(settings, transport=httpx.MockTransport(too_broad), resolve_dns=False)
    with pytest.raises(InvalidOptions, match="narrower search"):
        await TexasComptrollerAdapter(http).execute(
            "account_status.search",
            TexasComptrollerOptions(name="Carrier", limit=2),
            request_id="test",
        )
    await http.close()


def test_tdlr_requires_a_bounded_filter() -> None:
    with pytest.raises(ValueError):
        TDLRLicenseOptions()
    with pytest.raises(ValueError):
        TDLRLicenseOptions(license_type="AIRREF", limit=101)


def test_golden_records_are_versioned_evidence() -> None:
    payload = json.loads((ROOT / "scripts/acceptance/money/records.json").read_text())
    assert len(payload["records"]) == 42
    assert all(record["fields"] and record["workflow"] for record in payload["records"])


# ---------------------------------------------------------------------------
# Regression tests for subject and geography fit in the money workflows. The
# runner must not present records from unrelated subjects as one answer: the
# property point's state is checked against a FEMA panel identifier, screening
# rows stay tied to their queried name, and TDLR/Comptroller rows stay
# separate candidates unless a name corresponds (and even then, unresolved).
# ---------------------------------------------------------------------------


def _noaa_rows_csv() -> str:
    header = (
        "EVENT_ID,STATE,CZ_NAME,EVENT_TYPE,BEGIN_DATE_TIME,END_DATE_TIME,"
        "DEATHS_DIRECT,INJURIES_DIRECT,DAMAGE_PROPERTY,BEGIN_LAT,BEGIN_LON,WFO\n"
    )
    rows = (
        "5510001,FLORIDA,MIAMI-DADE,Thunderstorm Wind,12-MAR-25 14:30:00,"
        "12-MAR-25 15:10:00,0,0,5000,25.7617,-80.1918,MFL\n"
        "5510002,FLORIDA,BROWARD,Thunderstorm Wind,03-JUN-25 18:05:00,"
        "03-JUN-25 18:40:00,0,0,0,26.1223,-80.2124,MFL\n"
        "5510003,FLORIDA,DUVAL,Thunderstorm Wind,21-AUG-25 17:45:00,"
        "21-AUG-25 18:20:00,0,0,0,30.3322,-81.6557,JAX\n"
    )
    return header + rows


def _run(handler, payload):
    settings = Settings.model_construct()
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    ) as client:
        return client.post("/v1/workflows/run", json=payload).raise_for_status().json()


def _fema_and_noaa(csv: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "hazards.fema.gov":
            return httpx.Response(200, content=_fixture("fema_miami.json"))
        if request.url.host == "www.ncei.noaa.gov":
            if request.url.path.rstrip("/").endswith("csvfiles"):
                body = '<a href="StormEvents_details-ftp_v1.0_d2025_c20261119.csv.gz">details</a>'
                return httpx.Response(200, text=body)
            return httpx.Response(200, content=gzip.compress(csv.encode("latin-1")))
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    return handler


def test_property_workflow_excludes_mismatched_state_storm_rows() -> None:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    nonapi._STORM_INDEX_AT = 0.0
    report = _run(
        _fema_and_noaa(_fixture("storm_georgia.csv").decode("latin-1")),
        {
            "workflow": "property-risk",
            "inputs": {
                "latitude": 25.7617,
                "longitude": -80.1918,
                "year": 2025,
                "state": "Georgia",
            },
            "limit": 3,
        },
    )
    # The old shipped example paired the Miami point with Georgia storm rows.
    assert [row["key"] for row in report["rows"]] == ["fema-nfhl:12086C:AE:25.7617:-80.1918"]
    joined = " ".join(report["coverage"]["limitations"])
    assert "Florida" in joined and "Georgia" in joined
    assert report["coverage"]["investigations"]["storm_state_fit"] == {
        "universe": "Returned storm rows",
        "considered": 3,
        "checked": 3,
        "verified": 0,
    }
    assert report["status"] == "partial"
    # The raw Georgia rows stay in the source for review.
    georgia_titles = [record["title"] for record in report["sources"][1]["records"]]
    assert len(georgia_titles) == 3 and all("Georgia" in title for title in georgia_titles)


def test_property_workflow_links_matching_state_and_labels_statewide() -> None:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    nonapi._STORM_INDEX_AT = 0.0
    report = _run(
        _fema_and_noaa(_noaa_rows_csv()),
        {
            "workflow": "property-risk",
            "inputs": {
                "latitude": 25.7617,
                "longitude": -80.1918,
                "year": 2025,
                "state": "Florida",
            },
            "limit": 3,
        },
    )
    keys = [row["key"] for row in report["rows"]]
    assert keys[0] == "fema-nfhl:12086C:AE:25.7617:-80.1918"
    assert len(keys) == 4
    for row in report["rows"][1:]:
        link = row["links"]["point"]
        assert link["status"] == "match"
        assert "matches the state FIPS prefix of flood panel 12086C" in link["reason"]
        assert row["fields"]["point.identifiers"]["value"]["dfirm_id"] == "12086C"
        assert "Statewide Florida storm report" in row["gaps"]["scope"]
        assert "km from the point" in row["gaps"]["scope"]
    # The Miami-area event and the Jacksonville event report different distances.
    near, mid, far = (row["gaps"]["scope"] for row in report["rows"][1:])
    assert "0 km from the point" in near and " km from the point" in far
    assert near != far and mid != far
    assert report["coverage"]["investigations"]["storm_state_fit"]["verified"] == 3
    assert report["rows"][1]["fields"]["STATE"]["value"] == "FLORIDA"


def test_counterparty_workflow_keeps_unrelated_screening_hits_off_the_carrier() -> None:
    clear_snapshot_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "safer.fmcsa.dot.gov":
            return httpx.Response(200, text=_fixture("fmcsa_264184.html").decode("latin-1"))
        if request.url.host == "data.trade.gov":
            return httpx.Response(200, content=_fixture("csl_subset.csv"))
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {
            "workflow": "counterparty-risk",
            "inputs": {"carrier_usdot": "264184", "name": "Supachoke"},
        },
    )
    carrier, hit = report["rows"]
    assert carrier["fields"]["title"]["value"] == "SCHNEIDER NATIONAL CARRIERS INC"
    assert "does not correspond to this carrier's legal name" in carrier["gaps"]["screening"]
    assert "not attributed to the carrier" in hit["gaps"]["carrier"]
    assert "carrier" not in hit["links"]
    assert any(
        "does not correspond to the carrier's legal name" in note
        for note in report["coverage"]["limitations"]
    )


def test_counterparty_workflow_links_a_corresponding_name_and_marks_other_parties() -> None:
    clear_snapshot_cache()
    csv = (
        "_id,source,entity_number,type,programs,name,title,addresses,alt_names,"
        "citizenships,dates_of_birth,nationalities,places_of_birth,source_list_url,ids,remarks\n"
        "EL-77,Entity List (DTC) - Commerce Department,EL-77,Entity,,"
        'SCHNEIDER NATIONAL CARRIERS INC,,,,,,,https://example.gov/,,""\n'
        "EL-78,Entity List (DTC) - Commerce Department,EL-78,Entity,,"
        '"SCHNEIDER NATIONAL CARRIERS DE MEXICO SA DE CV",,,,,,,https://example.gov/,,""\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "safer.fmcsa.dot.gov":
            return httpx.Response(200, text=_fixture("fmcsa_264184.html").decode("latin-1"))
        if request.url.host == "data.trade.gov":
            return httpx.Response(200, text=csv)
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {
            "workflow": "counterparty-risk",
            "inputs": {"carrier_usdot": "264184", "name": "Schneider National Carriers"},
        },
    )
    by_title = {row["fields"]["title"]["value"]: row for row in report["rows"]}
    [carrier] = [
        row for row in report["rows"] if "usdot_number" in row["fields"]["identifiers"]["value"]
    ]
    same_name = by_title["SCHNEIDER NATIONAL CARRIERS INC"]
    other_party = by_title["SCHNEIDER NATIONAL CARRIERS DE MEXICO SA DE CV"]
    assert "screening" not in carrier["gaps"]
    assert same_name["links"]["carrier"]["status"] == "unresolved"
    assert same_name["fields"]["carrier.identifiers"]["value"]["usdot_number"] == "264184"
    assert other_party["links"]["carrier"]["status"] == "different"
    assert "do not correspond" in other_party["links"]["carrier"]["reason"]


_LICENSES = [
    ("TACLA00001392C", "SMITH, JOHN (DAIKIN COMFORT TECHNOLOGIES NA INC)"),
    ("TACLA00002910C", "JONES, AMY (DAIKIN APPLIED AMERICAS INC)"),
    ("TACLA00010991C", "BROWN, LEE (ACME HEATING LLC)"),
]


def _tdlr_html(licenses: list[tuple[str, str]] = _LICENSES) -> str:
    row = (
        "<tr><td>{number}</td><td>05/30/2027</td><td>{name}</td><td>DALLAS</td>"
        "<td>75201</td><td>DALLAS</td><td>214-555-0100</td>"
        '<td><a href="SearchResultDetail.asp?LIC={number}">detail</a></td></tr>'
    )
    rows = "".join(row.format(number=number, name=name) for number, name in licenses)
    return f"<html><body>{len(licenses)} Records Found<table>{rows}</table></body></html>"


_COMPTROLLER_ROWS = [
    {"name": "DAIKIN COMFORT TECHNOLOGIES NA INC", "taxpayerId": "32047342185"},
    {"name": "Daikin Applied Americas Inc", "taxpayerId": "32047359901"},
    {"name": "TESLA LOUISIANA INC", "taxpayerId": "12009321865"},
]


def test_growth_workflow_keeps_distinct_firms_and_name_leads_separate() -> None:
    clear_snapshot_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.tdlr.texas.gov":
            return httpx.Response(200, text=_tdlr_html())
        if request.url.host == "comptroller.texas.gov":
            return httpx.Response(200, json={"success": True, "data": _COMPTROLLER_ROWS})
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {"workflow": "growth-signals", "inputs": {"license_type": "AIRREF", "name": "Daikin"}},
    )
    by_title = {row["fields"]["title"]["value"]: row for row in report["rows"]}
    smith = by_title["SMITH, JOHN (DAIKIN COMFORT TECHNOLOGIES NA INC)"]
    tesla = by_title["TESLA LOUISIANA INC"]
    brown = by_title["BROWN, LEE (ACME HEATING LLC)"]
    # A corresponding employer/account name becomes an unresolved association.
    assert smith["links"]["comptroller"]["status"] == "unresolved"
    assert smith["fields"]["comptroller.identifiers"]["value"]["taxpayer_id"] == "32047342185"
    assert "not confirmed to be one entity" in smith["links"]["comptroller"]["reason"]
    matched_account = by_title["DAIKIN COMFORT TECHNOLOGIES NA INC"]
    assert matched_account["links"]["tdlr"]["status"] == "unresolved"
    # Everything else stays a name-only candidate with a cited reason.
    assert "identity" in tesla["gaps"] and "identity" in brown["gaps"]
    assert not tesla["links"] and not brown["links"]
    assert any("several distinct names" in note for note in report["coverage"]["limitations"])
    assert report["status"] == "partial"


def _growth(licenses: list[tuple[str, str]], accounts: list[tuple[str, str]]) -> dict[str, dict]:
    """Each row of the workflow by its license number or taxpayer ID."""
    clear_snapshot_cache()
    held = [{"taxpayerId": number, "name": name} for number, name in accounts]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.tdlr.texas.gov":
            return httpx.Response(200, text=_tdlr_html(licenses))
        return httpx.Response(200, json={"success": True, "data": held})

    report = _run(
        handler,
        {"workflow": "growth-signals", "inputs": {"license_type": "AIRREF", "name": "Example"}},
    )
    found = {}
    for row in report["rows"]:
        ids = row["fields"]["identifiers"]["value"]
        found[ids.get("taxpayer_id") or ids["license_number"]] = row
    assert len(found) == len(licenses) + len(accounts)
    return found


@pytest.mark.parametrize("order", [1, -1])
def test_growth_workflow_links_every_license_of_one_employer(order: int) -> None:
    licenses = [
        ("TACLA00000001C", "SMITH, JOHN (EXAMPLE COOLING LLC)"),
        ("TACLA00000002C", "JONES, AMY (EXAMPLE COOLING LLC)"),
    ][::order]
    rows = _growth(licenses, [("32000000001", "EXAMPLE COOLING LLC")])
    for number, _ in licenses:
        row = rows[number]
        assert row["links"]["comptroller"]["status"] == "unresolved"
        assert row["fields"]["comptroller.identifiers"]["value"]["taxpayer_id"] == "32000000001"
        assert "identity" not in row["gaps"]
    # Two licenses fit the account, so it names their number and takes the fields of neither.
    account = rows["32000000001"]
    assert not account["links"] and not any(key.startswith("tdlr.") for key in account["fields"])
    assert "2 TDLR licenses carry this name" in account["gaps"]["identity"]


@pytest.mark.parametrize("order", [1, -1])
def test_growth_workflow_does_not_choose_between_two_accounts_of_one_name(order: int) -> None:
    accounts = [
        ("32000000001", "EXAMPLE COOLING LLC"),
        ("32000000002", "EXAMPLE COOLING INC"),
    ][::order]
    rows = _growth([("TACLA00000001C", "SMITH, JOHN (EXAMPLE COOLING LLC)")], accounts)
    held = rows["TACLA00000001C"]
    assert not held["links"] and not any(key.startswith("comptroller.") for key in held["fields"])
    assert "2 franchise-tax accounts carry this name" in held["gaps"]["identity"]
    # The license names one employer, so it cannot be put on both accounts.
    for number, _ in accounts:
        assert not rows[number]["links"]
        assert "A TDLR license carries this name" in rows[number]["gaps"]["identity"]
        assert "so does another franchise-tax account" in rows[number]["gaps"]["identity"]


# ---------------------------------------------------------------------------
# An answer that cannot be read must never look like an empty result.
# ---------------------------------------------------------------------------


async def _read(adapter, capability, options, response: httpx.Response):
    settings = Settings.model_construct()
    transport = httpx.MockTransport(lambda request: response)
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        return await adapter(http).execute(capability, options, request_id="test")
    finally:
        await http.close()


async def _carrier(page: str, query: str = "123", kind: str = "USDOT", status: int = 200):
    options = FmcsaCarrierOptions(query=query, kind=kind)
    response = httpx.Response(status, text=page)
    return await _read(FmcsaSaferAdapter, "carriers.get", options, response)


def _snapshot(*cells: tuple[str, str], end: str = "</TD>") -> str:
    rows = "".join(
        f'<TR><TH SCOPE="ROW"><A href="saferhelp.aspx#x">{label}:</A></TH>\n'
        f"<TD><FONT><B>{value}&nbsp;{end}</TR>"
        for label, value in cells
    )
    layout = '<TR><TH SCOPE="COL"><div class="hidden">SAFER Layout</div></TH></TR>'
    return f"<TITLE>SAFER Web - Company Snapshot</TITLE><TABLE>{layout}{rows}</TABLE>"


_CARRIER_CELLS = (
    ("Legal Name", "ACME HAULING LLC"),
    ("USDOT Number", "123"),
    ("USDOT Status", "<!--ACTIVE--> ACTIVE"),
    ("Power Units", "7"),
)


@pytest.mark.parametrize("end", ["</TD>", ""])
async def test_safer_reads_a_snapshot_and_names_the_fields_it_lacks(end: str) -> None:
    result = await _carrier(_snapshot(*_CARRIER_CELLS, end=end))
    carrier = result.data["carrier"]
    # The layout heading above the first label must not swallow it.
    assert carrier["legal_name"] == "ACME HAULING LLC"
    assert (carrier["usdot_status"], carrier["power_units"]) == ("ACTIVE", "7")
    assert "drivers" in result.data["note"] and "power_units" not in result.data["note"]


async def test_safer_reads_a_broker_without_a_usdot_number() -> None:
    page = _snapshot(("Legal Name", "ACME FREIGHT LLC"), ("USDOT Number", ""))
    result = await _carrier(page, kind="MC_MX")
    assert result.data["carrier"]["legal_name"] == "ACME FREIGHT LLC"
    assert result.data["carrier"]["usdot_number"] == ""
    with pytest.raises(UpstreamError, match="could not be read"):
        await _carrier(page)


async def test_safer_full_page_has_no_note() -> None:
    page = _fixture("fmcsa_264184.html").decode("latin-1")
    result = await _carrier(page, query="264184")
    assert result.data["carrier"]["drivers"] == "11,335"
    assert "note" not in result.data


@pytest.mark.parametrize(
    "page",
    [
        "<TITLE>SAFER Web - Company Snapshot RECORD NOT FOUND</TITLE><B>Record Not Found</B>",
        "<TITLE>SAFER Web</TITLE><FONT>No records matching <B>USDOT Number = 123</B></FONT>",
    ],
)
async def test_safer_says_when_fmcsa_has_no_such_carrier(page: str) -> None:
    with pytest.raises(ResourceNotFound, match="no record for USDOT 123"):
        await _carrier(page)


async def test_safer_inactive_carrier_is_not_a_missing_one() -> None:
    page = (
        "<TITLE>SAFER Web - Company Snapshot RECORD INACTIVE</TITLE><B>Record Inactive</B> The "
        "record matching <B>USDOT Number = 123</B> is <B>INACTIVE</B> in the SAFER database."
    )
    with pytest.raises(ResourceNotFound, match="The carrier exists") as caught:
        await _carrier(page)
    assert caught.value.details == {"usdot_status": "INACTIVE"}


async def test_safer_name_search_returns_the_choices() -> None:
    link = "query.asp?searchtype=ANY&amp;query_type=queryCarrierSnapshot&amp;query_param=USDOT"
    page = (
        "<TITLE>SAFER WEB - Select Company</TITLE>Possible Keyword Matches"
        f'<A href="{link}&amp;query_string=123&amp;original_query_param=NAME">ACME HAULING</A>'
        f"<a href='{link}&query_string=456'><b>ACME MOVERS</b></a>"
    )
    with pytest.raises(InvalidOptions, match="2 possible carriers") as caught:
        await _carrier(page, query="Acme", kind="NAME")
    assert caught.value.details["candidates"] == [
        {"usdot_number": "123", "name": "ACME HAULING"},
        {"usdot_number": "456", "name": "ACME MOVERS"},
    ]


@pytest.mark.parametrize(
    ("page", "status", "error"),
    [
        ("<html>Request blocked. Record not found in cache.</html>", 200, UpstreamError),
        ("<html>This page requires scripting to be enabled.</html>", 200, UpstreamError),
        (_snapshot(("Company", "ACME HAULING LLC"), ("Number", "123")), 200, UpstreamError),
        ("Access Denied", 403, UpstreamRejected),
        ("Slow down", 429, UpstreamRateLimited),
    ],
)
async def test_safer_unreadable_or_refused_names_the_next_step(page, status, error) -> None:
    with pytest.raises(error, match="says nothing about the carrier") as caught:
        await _carrier(page, query="00123", status=status)
    call = caught.value.details["next_call"]
    assert (call["provider"], call["capability"]) == (
        "portal-data-transportation-gov",
        "records.query",
    )
    assert call["options"]["filters"] == [{"column": "dot_number", "op": "eq", "value": "123"}]


async def test_tdlr_opens_the_license_itself_when_one_fits() -> None:
    page = """<th> Name and Location</th><th> Other Information </th></tr><tr>
      <td nowrap> DOE, PAT<BR>MADE UP AIR INC<BR>&nbsp;<BR>&nbsp;County:&nbsp;DALLAS <hr>No DBA<BR>
      </td><td><br /><b>Air Conditioning/Refrigeration Contractor</b><br>License #: TACLA00000001E
      <BR>Expiration Date: 03/22/2027<BR>Type: AE<BR>License Status: Active<br>Original License
      Issue Date: 03/06/2012 <br /></td></tr></table>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            link = "SearchResultDetail.asp?1=AIRREF00000001&2=AE"
            return httpx.Response(302, headers={"location": link}, text="moved")
        return httpx.Response(200, text=page)

    http = HttpGateway(
        Settings.model_construct(), transport=httpx.MockTransport(handler), resolve_dns=False
    )
    result = await TexasTDLRAdapter(http).execute(
        "licenses.search", TDLRLicenseOptions(name="Made-Up Air"), request_id="test"
    )
    await http.close()
    (row,) = result.data["licenses"]
    assert row["license_number"] == "TACLA00000001E" and row["county"] == "DALLAS"
    assert row["name"] == "DOE, PAT (MADE UP AIR INC)" and row["status"] == "Active"
    assert row["name_match"] == "same_but_ending_or_short_form"


async def test_tdlr_changed_page_is_not_an_empty_result() -> None:
    def search(page: str):
        options = TDLRLicenseOptions(name="Acme")
        response = httpx.Response(200, text=page)
        return _read(TexasTDLRAdapter, "licenses.search", options, response)

    changed = _tdlr_html().replace("SearchResultDetail", "Detail")
    for page in ("<html>Checking your browser</html>", changed):
        with pytest.raises(UpstreamError, match="not evidence"):
            await search(page)
    with pytest.raises(UpstreamError, match="not evidence"):
        await search('License Data Search Results.<tr><td><a href="SearchResultDetail.asp?1=A">A')

    # The publisher's own results page with no license on it.
    for page in ("License Data Search Results. Search Again | Back", "<p>0 Records Found</p>"):
        empty = await search(page)
        assert empty.data["licenses"] == [] and "note" not in empty.data

    short = '<tr><td><a href="SearchResultDetail.asp?1=B">B</a></td></tr></table>'
    partial = await search(_tdlr_html().replace("</table>", short))
    assert partial.data["count"] == 3
    assert partial.data["note"].startswith("1 licenses could not be read")


async def test_comptroller_changed_answer_is_not_an_empty_result() -> None:
    def search(payload: dict):
        options = TexasComptrollerOptions(name="Acme")
        response = httpx.Response(200, json={"success": True, **payload})
        return _read(TexasComptrollerAdapter, "account_status.search", options, response)

    renamed = [{"entityName": "ACME LLC"}]
    for payload in ({}, {"results": renamed}, {"data": renamed}, {"data": [], "count": 4}):
        with pytest.raises(UpstreamError, match="not evidence"):
            await search(payload)
    for payload in ({"data": []}, {"data": [], "count": 0}, {"count": 0}):
        none = (await search(payload)).data
        assert none["organizations"] == [] and none["count"] == none["total"] == 0
    partial = await search({"data": [{"name": "ACME LLC"}, *renamed]})
    # The ending differs, so the row is a near match and not the same name.
    assert partial.data["organizations"] == [
        {"name": "ACME LLC", "name_match": "same_but_ending_or_short_form"}
    ]
    assert partial.data["note"].startswith("1 accounts could not be read")


async def test_fema_changed_answer_is_not_a_point_without_a_zone() -> None:
    def lookup(payload: dict):
        options = FemaFloodOptions(latitude=0.0, longitude=0.0)
        response = httpx.Response(200, json=payload)
        return _read(FemaFloodAdapter, "flood_zones.lookup", options, response)

    renamed = {"attributes": {"ZONE": "AE"}}
    for payload in ({"error": {"code": 400}}, {"features": None}, {"features": [renamed]}):
        with pytest.raises(UpstreamError, match="not evidence"):
            await lookup(payload)
    good = {"attributes": {"DFIRM_ID": "12086C", "FLD_ZONE": "AE"}}
    partial = await lookup({"features": [good, renamed]})
    assert partial.data["count"] == 1 and partial.data["note"].startswith("1 zones")


async def test_bulk_files_replaced_by_a_web_page_are_not_empty_results() -> None:
    page = httpx.Response(200, text="<html><body>Down for maintenance</body></html>")
    clear_snapshot_cache()
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(
            ConsolidatedScreeningAdapter,
            "entities.search",
            ScreeningSearchOptions(query="Acme"),
            page,
        )
    nonapi._STORM_INDEX.clear()
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(NoaaStormEventsAdapter, "events.search", StormEventOptions(), page)

    clear_snapshot_cache()
    screened = await _read(
        ConsolidatedScreeningAdapter,
        "entities.search",
        ScreeningSearchOptions(query="Nobody By This Name"),
        httpx.Response(200, content=_fixture("csl_subset.csv")),
    )
    assert screened.data["entities"] == [] and screened.data["total"] == 0
    clear_snapshot_cache()


async def test_storm_file_with_no_matching_event_stays_empty() -> None:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    transport = httpx.MockTransport(_fema_and_noaa(_noaa_rows_csv()))
    http = HttpGateway(Settings.model_construct(), transport=transport, resolve_dns=False)
    options = StormEventOptions(year=2025, state="Ohio")
    result = await NoaaStormEventsAdapter(http).execute("events.search", options, request_id="test")
    await http.close()
    assert result.data["events"] == [] and result.data["total"] == 0
    clear_snapshot_cache()
