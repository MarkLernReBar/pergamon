"""FMCSA's monthly and authority tables, which answer without a token."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers import sales_sources
from pergamon.providers.nonapi import POWER_UNITS_ONLY
from pergamon.providers.sales_sources import CarrierSearch, FmcsaCensusAdapter

MONTHLY = "/resource/kjg3-diqy.json"
AUTHORITY = "/resource/b7hi-urve.json"
POLICIES = "/resource/6w58-hmdi.json"
FULL = "/resource/az4n-8mr2.json"
FULL_WITH_TOKEN = "/api/v3/views/az4n-8mr2/query.json"
LOADED = {
    MONTHLY: "Sun, 13 Dec 2026 07:05:05 GMT",
    AUTHORITY: "Fri, 25 Dec 2026 06:10:38 GMT",
    POLICIES: "Fri, 25 Dec 2026 06:09:37 GMT",
}
MOVER = {
    "dot_number": "900001",
    "legal_name": "EXAMPLE MOVERS INC",
    "dba_name": "EXAMPLE VAN LINES",
    "carrier_operation": "A",
    "hm_flag": "false",
    "pc_flag": "false",
    "phy_street": "1 MAIN ST",
    "phy_city": "AUSTIN",
    "phy_state": "TX",
    "phy_zip": "78701",
    "phy_country": "US",
    "mailing_street": "PO BOX 1",
    "mailing_city": "DALLAS",
    "mailing_state": "TX",
    "mailing_zip": "75201",
    "telephone": "(512) 555-0100",
    "fax": "(512) 555-0101",
    "email_address": "OFFICE@EXAMPLE.ORG",
    "mcs150_date": "31-OCT-26",
    "mcs150_mileage": "250000",
    "mcs150_mileage_year": "2025",
    "add_date": "01-JUN-74",
    "nbr_power_unit": "12",
    "driver_total": "15",
    "recent_mileage": "260000",
    "recent_mileage_year": "2026",
    "vmt_source_id": "2",
    "private_only": "false",
    "authorized_for_hire": "true",
    "private_property": "true",
    "us_mail": "false",
    "op_other": "N",
}
HELD = {
    "docket_number": "MC900001",
    "usdot_number": "900001",
    "op_auth_type": "Motor Carrier of Household Goods",
    "op_auth_status": "Active",
    "min_cov_amount": "750000.000000000000000000",
    "cargo_req": "true",
    "bond_req": "false",
    "bipd_file": "1000000.000000000000000000",
    "cargo_file": "true",
    "bond_file": "false",
    "bus_undeliverable_mail": "true",
    "mail_undeliverable_mail": "false",
    "legal_name": "EXAMPLE MOVERS INC",
    "dba_name": "EXAMPLE VAN LINES",
    "bus_street_po": "1 MAIN ST",
    "bus_city": "AUSTIN",
    "bus_state_code": "TX",
    "bus_ctry_code": "US",
    "bus_zip_code": "78701",
    "bus_telno": "5125550100",
}
# The last row in the monthly table, two weeks before its load day.
LAST_ROW = [{"add_date": "31-OCT-26"}, {"add_date": "27-NOV-26"}]
POLICY = {
    "docket_number": "MC900001",
    "usdot_number": "900001",
    "ins_form_code": "BMC-91X",
    "ins_type_code": "1",
    "ins_class_code": "P",
    "max_cov_amount": "750000.00",
    "underl_lim_amount": "0.00",
    "policy_no": "TEST-1",
    "effective_date": "20260908",
    "insurance_company_name": "Example Insurance Company",
    "trans_date": "20260909",
}


@pytest.fixture(autouse=True)
def christmas(monkeypatch) -> None:
    class Today(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, tzinfo=UTC)

    monkeypatch.setattr(sales_sources, "datetime", Today)


class Portal:
    """Answers by table and keeps every query."""

    def __init__(self, tables=None, total="1", status=None) -> None:
        self.tables = tables or {}
        self.total = total
        self.status = status or {}
        self.last_row = LAST_ROW
        self.seen: list[tuple[str, str]] = []

    def queries(self, path: str) -> list[str]:
        return [query for where, query in self.seen if where == path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = request.url.params.get("$query") or request.url.params.get("$where") or ""
        if request.method == "POST":
            query = json.loads(request.content)["query"]
        if "distinct add_date" in query and path not in self.status:
            return httpx.Response(200, json=self.last_row)
        self.seen.append((path, query))
        # A zero wait keeps the gateway's own retries quick.
        if path in self.status:
            return httpx.Response(self.status[path], headers={"retry-after": "0"}, json={})
        headers = {"last-modified": LOADED[path]} if path in LOADED else {}
        if " JOIN " in query:
            headers = {"last-modified": LOADED[AUTHORITY]}
        if " as total" in query:
            return httpx.Response(200, json=[{"total": self.total}], headers=headers)
        return httpx.Response(200, json=self.tables.get(path, []), headers=headers)


async def _call(settings, portal, options, capability="carriers.search"):
    http = HttpGateway(settings, transport=httpx.MockTransport(portal), resolve_dns=False)
    try:
        return await call_adapter(FmcsaCensusAdapter(settings, http), capability, options)
    finally:
        await http.close()


def _with_token(settings):
    return settings.model_copy(update={"socrata_app_token": "free-token"})


async def test_without_a_token_the_monthly_table_answers(settings) -> None:
    portal = Portal({MONTHLY: [MOVER]})
    result = await _call(
        settings,
        portal,
        {
            "name": "o'brien 50%",
            "dba_name": "van",
            "state": "tx",
            "city": "Austin",
            "zip_prefix": "787",
            "min_trucks": 5,
            "max_trucks": 20,
            "min_drivers": 3,
            "hazmat": False,
            "limit": 1,
            "offset": 4,
        },
    )
    ((path, query),) = portal.seen
    assert path == MONTHLY
    assert query == (
        "SELECT * WHERE `phy_state` = 'TX' AND `phy_city` = 'AUSTIN' "
        "AND starts_with(upper(`phy_zip`),upper('787')) AND `nbr_power_unit`::number >= 5 "
        "AND `nbr_power_unit`::number <= 20 AND `driver_total`::number >= 3 "
        "AND `hm_flag` = 'false' AND dba_name like '%VAN%' "
        "AND (legal_name like '%O''BRIEN%' OR dba_name like '%O''BRIEN%') "
        "AND (legal_name like '%50_%' OR dba_name like '%50_%') "
        # A company with exactly this name comes first.
        "ORDER BY case(dba_name='O''BRIEN 50%' OR legal_name='O''BRIEN 50%',0,true,1),"
        "dot_number LIMIT 1 OFFSET 4"
    )
    (carrier,) = result.data["carriers"]
    assert carrier == {
        "legal_name": "EXAMPLE MOVERS INC",
        "dba_name": "EXAMPLE VAN LINES",
        "usdot_number": "900001",
        "address": "1 MAIN ST, AUSTIN TX 78701",
        "country": "US",
        "mailing_address": "PO BOX 1, DALLAS TX 75201",
        "phone": "(512) 555-0100",
        "fax": "(512) 555-0101",
        "email_filed_by_company": "OFFICE@EXAMPLE.ORG",
        "power_units": 12,
        "count_warning": None,
        "counts_note": POWER_UNITS_ONLY,
        "measures_not_given": ["total_trucks", "straight_trucks", "buses", "equipment"],
        "drivers": 15,
        "operating_area": "interstate",
        "private_fleet": False,
        "operation": "authorized for hire; private property",
        "hazmat": False,
        "passenger_carrier": False,
        "annual_miles": 250_000,
        "annual_miles_year": "2025",
        "recent_miles": 260_000,
        "recent_miles_year": "2026",
        "recent_miles_source": "safety audit",
        "registered": "1974-06-01",
        "counts_filed": "2026-10-31",
        "active": True,
        "name_match": "part_of_a_word",
        "record_url": sales_sources._record_url("900001"),
    }
    # The day the rows end, not the day FMCSA loaded them.
    assert (result.data["table"], result.data["data_date"]) == ("monthly", "2026-11-27")
    assert result.data["table_loaded"] == "2026-12-13"
    assert "newest company registered on 2026-11-27" in result.data["note"]
    assert "some belong to one person" in result.data["note"]
    assert result.source_urls == ["https://data.transportation.gov/d/kjg3-diqy"]
    assert result.page.next_cursor == "5"
    assert result.primitives[0].identifiers == {"usdot_number": "900001"}


async def test_movers_are_joined_to_the_authority_register(settings) -> None:
    bigger = MOVER | {"dot_number": "900005", "nbr_power_unit": "90"}
    portal = Portal({MONTHLY: [bigger, MOVER], AUTHORITY: [HELD]}, total="106")
    options = {
        "authority": "household_goods",
        "sort_by_trucks": True,
        "include_total": True,
        "limit": 2,
    }
    result = await _call(settings, portal, options)
    page, count, rows = portal.queries(MONTHLY)
    join = (
        "JOIN (SELECT usdot_number FROM @b7hi-urve WHERE op_auth_type="
        "'Motor Carrier of Household Goods' AND op_auth_status='Active' GROUP BY usdot_number) "
        "AS a ON @a.usdot_number=dot_number"
    )
    assert page == (
        f"SELECT dot_number {join} ORDER BY case({sales_sources._DOUBTFUL},1,true,0),"
        "`nbr_power_unit`::number DESC NULL LAST,dot_number::number LIMIT 2 OFFSET 0"
    )
    assert count.startswith("SELECT count(*) as total,") and count.endswith(join)
    assert rows == "SELECT * WHERE dot_number in('900005','900001') LIMIT 100"
    (granted,) = portal.queries(AUTHORITY)
    assert granted == "SELECT * WHERE usdot_number in('900005','900001') LIMIT 5000"
    first, second = result.data["carriers"]
    assert (first["power_units"], first["authorities"]) == (90, [])
    assert second["authorities"] == [
        {
            "type": "Motor Carrier of Household Goods",
            "status": "Active",
            "docket_number": "MC900001",
            "insurance_required_usd": 750_000,
            "insurance_on_file_usd": 1_000_000,
            "cargo_insurance_required": True,
            "cargo_insurance_on_file": True,
            "bond_required": False,
            "bond_on_file": False,
        }
    ]
    # The joined answer carries the authority table's date, not the truck counts' date.
    assert result.data["table_loaded"] == "2026-12-13"
    assert result.data["total"] == result.page.total == 106
    assert result.page.next_cursor == "2"
    assert "in-state movers are missing" in result.data["note"]
    assert "Most brokers" not in result.data["note"]
    assert "lost one" not in result.data["note"]
    assert result.source_urls[1] == "https://data.transportation.gov/d/b7hi-urve"


async def test_a_joined_page_keeps_the_order_of_the_search(settings) -> None:
    small = MOVER | {"dot_number": "900006", "nbr_power_unit": "3"}

    class Shuffled(Portal):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            query = request.url.params["$query"]
            if query.startswith("SELECT * WHERE dot_number in("):
                self.tables[MONTHLY] = [small, MOVER]
            return super().__call__(request)

    portal = Shuffled({MONTHLY: [MOVER, small, {"dot_number": "900007"}]})
    result = await _call(settings, portal, {"authority": "household_goods", "limit": 3})
    assert [c["power_units"] for c in result.data["carriers"]] == [12, 3]
    assert "1 companies had no name or number" in result.data["note"]
    assert result.page.next_cursor == "3"


@pytest.mark.parametrize(
    ("options", "part"),
    [
        (
            {"authority": "property_broker", "authority_status": "inactive"},
            "op_auth_type='Broker of Property (Except Household Goods)' AND "
            "op_auth_status='Inactive'",
        ),
        ({"state": "TX", "authority_status": "pending"}, " AND @a.op_auth_status='Pending' GROUP"),
        ({"state": "TX", "interstate": True}, "`carrier_operation` in('A')"),
        ({"state": "TX", "interstate": False}, "`carrier_operation` in('B','C')"),
        ({"state": "TX", "private_fleet": True}, "`private_only` = 'true'"),
        ({"state": "TX", "private_fleet": False}, "`private_only` = 'false'"),
        ({"state": "TX", "hazmat": True}, "`hm_flag` = 'true'"),
    ],
)
async def test_new_filters_use_the_monthly_table_even_with_a_token(settings, options, part) -> None:
    portal = Portal()
    result = await _call(_with_token(settings), portal, {**options, "monthly_table": True})
    assert part in portal.queries(MONTHLY)[0]
    assert not {path for path, _ in portal.seen} - {MONTHLY, AUTHORITY}
    assert result.data["data_date"] == "2026-11-27"
    note = result.data["note"]
    assert "No company in this table fits every filter" in note
    assert ("Most brokers and forwarders" in note) is ("authority" in options)
    assert ("lost one" in note) is ("authority_status" in options)
    options.pop("hazmat", None)
    if len(options) > 1 or "authority" in options:
        assert CarrierSearch(**options).needs_monthly


@pytest.mark.parametrize("name", list(sales_sources._AUTHORITY))
def test_every_published_authority_type_can_be_asked_for(name) -> None:
    search = CarrierSearch(authority=name)
    assert sales_sources._AUTHORITY[name] in search.build_authority_where()


@pytest.mark.parametrize(
    "options",
    [
        {"cargo": "household_goods", "state": "TX", "authority": "household_goods"},
        {"active_only": False, "state": "TX", "private_fleet": False},
        {"cargo": "garbage", "state": "TX", "monthly_table": True},
    ],
)
def test_one_search_cannot_need_both_tables(options) -> None:
    with pytest.raises(ValidationError, match="only in FMCSA's full register"):
        CarrierSearch(**options)


@pytest.mark.parametrize(
    "options",
    [
        {"min_trucks": 1_000_001},
        {"state": "TX", "limit": 101},
        {"state": "TX", "authority": "moving"},
        {"authority_status": "active"},
    ],
)
def test_bad_search_options_are_refused(options) -> None:
    with pytest.raises(ValidationError):
        CarrierSearch(**options)


@pytest.mark.parametrize("status", [429, 403])
async def test_a_refused_register_falls_back_whole(settings, status) -> None:
    portal = Portal({MONTHLY: [MOVER]}, status={FULL_WITH_TOKEN: status})
    options = {"state": "TX", "limit": 1, "include_total": True}
    result = await _call(_with_token(settings), portal, options)
    assert result.data["table"] == "monthly"
    assert result.data["total"] == 1
    assert "refused this search" in result.data["note"]
    assert "next page" not in result.data["note"]

    portal.total = "9"
    result = await _call(_with_token(settings), portal, options)
    assert "set monthly_table=true and offset=1" in result.data["note"]
    # A pager would ask the first register again and mix the two.
    assert result.page.next_cursor is None


async def test_a_later_page_never_switches_tables(settings) -> None:
    portal = Portal({MONTHLY: [MOVER]}, status={FULL_WITH_TOKEN: 429})
    with pytest.raises(UpstreamRateLimited, match="start again with monthly_table=true"):
        await _call(_with_token(settings), portal, {"state": "TX", "offset": 20})
    assert not portal.queries(MONTHLY)


async def test_a_broken_query_is_not_hidden_by_the_other_table(settings) -> None:
    portal = Portal({MONTHLY: [MOVER]}, status={FULL_WITH_TOKEN: 400})
    with pytest.raises(UpstreamError):
        await _call(_with_token(settings), portal, {"state": "TX"})
    assert not portal.queries(MONTHLY)


@pytest.mark.parametrize(
    ("options", "says"),
    [
        ({"cargo": "garbage"}, "cargo is only in this register"),
        ({"cargo": "household_goods"}, "use authority=household_goods instead of cargo"),
        ({"active_only": False}, "active_only=false is only in this register"),
    ],
)
async def test_options_only_the_full_register_has_say_so(settings, options, says) -> None:
    portal = Portal({MONTHLY: [MOVER]}, status={FULL: 429})
    with pytest.raises(UpstreamRateLimited, match=says) as caught:
        await _call(settings, portal, {"state": "TX", **options})
    assert "PERGAMON_SOCRATA_APP_TOKEN" in caught.value.message
    assert not portal.queries(MONTHLY)


async def test_the_full_register_still_answers_and_shows_its_date(settings, monkeypatch) -> None:
    monkeypatch.setitem(LOADED, FULL, "Thu, 24 Dec 2026 06:22:00 GMT")
    row = {"dot_number": 900002, "legal_name": "EXAMPLE HAULING LLC", "power_units": "40"}
    portal = Portal({FULL: [row | {"total_drivers": "2"}]})
    result = await _call(settings, portal, {"state": "TX", "cargo": "garbage"})
    assert (result.data["table"], result.data["data_date"]) == ("full register", "2026-12-24")
    assert "filing error" in result.data["carriers"][0]["count_warning"]
    assert "email_filed_by_company" not in result.data["carriers"][0]
    assert "authorities" not in result.data["carriers"][0]
    assert result.source_urls == ["https://data.transportation.gov/d/az4n-8mr2"]


async def test_a_local_copy_is_used_unless_the_monthly_table_is_asked_for(
    settings, monkeypatch, tmp_path
) -> None:
    (tmp_path / sales_sources.FMCSA_FLEETS_PARQUET).write_bytes(b"")
    row = {"dot_number": "900002", "legal_name": "EXAMPLE HAULING LLC"}
    monkeypatch.setattr(sales_sources, "query_fmcsa_fleets", lambda *_: ([row], 1))
    monkeypatch.setattr(sales_sources, "fmcsa_fleets_hold_equipment", lambda _: True)
    local = settings.model_copy(update={"lakehouse_dir": tmp_path})
    portal = Portal({MONTHLY: [MOVER]})
    result = await _call(local, portal, {"state": "TX"})
    assert (result.data["table"], result.data["total"], portal.seen) == ("local copy", 1, [])
    assert "your local copy" in result.data["note"]
    result = await _call(local, portal, {"state": "TX", "monthly_table": True})
    assert result.data["table"] == "monthly"


def test_a_date_limit_reads_text_dates() -> None:
    assert sales_sources._since("add_date", date(2024, 11, 5)) == (
        "((substring(add_date,4,6)='NOV-24' AND substring(add_date,1,2)>='05') "
        "OR substring(add_date,4,6) in('DEC-24') OR substring(add_date,8,2) in('25','26'))"
    )
    assert sales_sources._since("mcs150_date", date(2026, 12, 9)) == (
        "((substring(mcs150_date,4,6)='DEC-26' AND substring(mcs150_date,1,2)>='09'))"
    )
    # 1900 and 2000 end in the same two digits, so a very early limit is moved forward.
    assert "'JAN-56'" in sales_sources._since("add_date", date(1900, 1, 1))
    where = CarrierSearch(
        state="TX", registered_since="2026-10-15", updated_since="2025-02-01"
    ).build_monthly_where()
    assert "substring(add_date,4,6)='OCT-26'" in where
    assert "substring(mcs150_date,8,2) in('26')" in where


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("05-NOV-26", "2026-11-05"),
        ("31-DEC-99", "1999-12-31"),
        ("01-JUN-74", "1974-06-01"),
        ("05-XYZ-26", None),
        ("2026-11-05", None),
        (None, None),
    ],
)
def test_text_dates_become_real_dates(text, day) -> None:
    assert sales_sources._written_day(text) == day


async def test_odd_monthly_rows_stay_honest(settings) -> None:
    rows = [
        MOVER
        | {"nbr_power_unit": "7000", "driver_total": "2"}
        | {"mcs150_mileage_year": "0", "mcs150_mileage": "0", "recent_mileage_year": "5000"},
        {"dot_number": "900003", "op_other": "WOOD CHIPS", "legal_name": "EXAMPLE CHIPS"},
        {"dot_number": "900004"},
    ]
    portal = Portal({MONTHLY: rows})
    result = await _call(settings, portal, {"state": "TX", "limit": 3})
    first, second = result.data["carriers"]
    assert "filing error" in first["count_warning"]
    assert "1 of these counts look like filing errors" in result.data["note"]
    assert (first["annual_miles"], first["annual_miles_year"]) == (None, None)
    assert (first["recent_miles"], first["recent_miles_year"]) == (260_000, None)
    assert (second["operation"], second["power_units"]) == ("WOOD CHIPS", None)
    assert second["private_fleet"] is None
    assert "1 companies had no name or number" in result.data["note"]
    # A full page with an unreadable row is still a full page.
    assert result.page.next_cursor == "3"


async def test_an_empty_later_page_says_the_list_ended(settings) -> None:
    result = await _call(settings, Portal(), {"state": "TX", "offset": 40})
    assert "No more companies after this offset" in result.data["note"]
    assert result.page.next_cursor is None


async def test_replies_that_cannot_be_read_are_errors(settings, monkeypatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", staticmethod(lambda attempt: 0))
    portal = Portal({MONTHLY: {"message": "try later"}})
    with pytest.raises(UpstreamError):
        await _call(settings, portal, {"state": "TX"})
    portal = Portal({MONTHLY: [MOVER]}, total="many")
    counted = await _call(settings, portal, {"state": "TX", "include_total": True})
    assert (counted.data["count"], counted.data["total"]) == (1, None)
    assert "The total could not be read." in counted.data["note"]
    portal = Portal(status={MONTHLY: 429})
    with pytest.raises(UpstreamRateLimited, match="Wait a few minutes"):
        await _call(settings, portal, {"state": "TX"})

    def slow(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 40
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(UpstreamError, match="add a state or a city"):
        await _call(settings, slow, {"min_trucks": 5})


async def test_an_unreadable_data_date_is_said(settings, monkeypatch) -> None:
    monkeypatch.setitem(LOADED, MONTHLY, "soon")
    result = await _call(settings, Portal({MONTHLY: [MOVER]}), {"state": "TX"})
    assert result.data["table_loaded"] is None
    assert "on a date that could not be read" in result.data["note"]


async def test_authorities_and_insurance_for_one_carrier(settings) -> None:
    broker = HELD | {
        "op_auth_type": "Broker of Household Goods",
        "op_auth_status": "Inactive",
        "dba_name": "EXAMPLE BROKERAGE",
    }
    ending = POLICY | {"ins_form_code": "BMC-35", "effective_date": "20270118"}
    excess = POLICY | {"ins_class_code": "E", "underl_lim_amount": "750000.00"}
    portal = Portal({AUTHORITY: [HELD, broker], POLICIES: [ending, POLICY, POLICY, excess]})
    result = await _call(settings, portal, {"usdot_number": 900001}, "carriers.authority")
    assert {path for path, _ in portal.seen} == {AUTHORITY, POLICIES}
    assert all("WHERE usdot_number='900001'" in query for _, query in portal.seen)
    carrier = result.data["carrier"]
    assert carrier["dba_names"] == ["EXAMPLE VAN LINES", "EXAMPLE BROKERAGE"]
    assert (carrier["address"], carrier["phone"]) == ("1 MAIN ST, AUSTIN TX 78701", "5125550100")
    assert carrier["address_accepts_mail"] is True
    assert carrier["mailing_address_accepts_mail"] is False
    assert [a["status"] for a in carrier["authorities"]] == ["Active", "Inactive"]
    assert result.data["authority_count"] == 2
    assert result.data["active_authority_count"] == 1
    # The repeated policy is shown once, and a cancellation notice is not cover.
    assert result.data["insurance_filing_count"] == 2
    assert result.data["cancellation_notice_count"] == 1
    notice, policy, above = carrier["insurance"]
    assert (notice["kind"], notice["effective"]) == ("liability cancellation notice", "2027-01-18")
    assert policy == {
        "kind": "liability",
        "insurer": "Example Insurance Company",
        "limit_usd": 750_000,
        "above_usd": None,
        "layer": "primary",
        "effective": "2026-09-08",
        "received": "2026-09-09",
        "policy_number": "TEST-1",
        "form": "BMC-91X",
        "docket_number": "MC900001",
    }
    assert (above["layer"], above["above_usd"]) == ("excess", 750_000)
    assert result.data["data_date"] == "2026-12-25"
    assert "will end one policy on 2027-01-18" in result.data["note"]
    assert "No active or pending insurance" not in result.data["note"]
    assert "insurance_on_file_usd is liability cover" in result.data["note"]
    assert "amount on file is its bond" not in result.data["note"]
    assert result.primitives[0].id == "fmcsa-fleets:900001"
    assert len(result.source_urls) == 2


async def test_no_authority_says_what_the_company_is(settings) -> None:
    portal = Portal({MONTHLY: [MOVER | {"carrier_operation": "C"}]})
    result = await _call(settings, portal, {"usdot_number": "0900001"}, "carriers.authority")
    carrier = result.data["carrier"]
    assert (carrier["legal_name"], carrier["operating_area"]) == (
        "EXAMPLE MOVERS INC",
        "in-state only",
    )
    assert carrier["authorities"] == carrier["insurance"] == []
    assert "no operating authority on file" in result.data["note"]
    assert "No active or pending insurance" in result.data["note"]
    assert portal.queries(MONTHLY) == ["SELECT * WHERE dot_number='900001' LIMIT 1"]
    assert len(result.primitives) == 1

    result = await _call(settings, Portal(), {"usdot_number": "900009"}, "carriers.authority")
    assert "Check the number" in result.data["note"]
    assert result.primitives == []


@pytest.mark.parametrize("path", [AUTHORITY, POLICIES])
async def test_a_refused_authority_table_is_not_an_empty_answer(settings, path) -> None:
    portal = Portal({AUTHORITY: [HELD]}, status={path: 429})
    with pytest.raises(UpstreamRateLimited):
        await _call(settings, portal, {"usdot_number": "900001"}, "carriers.authority")


@pytest.mark.parametrize("number", ["", "0", "MC900001", "123456789"])
async def test_only_a_usdot_number_is_accepted(settings, number) -> None:
    with pytest.raises(ValidationError):
        await _call(settings, Portal(), {"usdot_number": number}, "carriers.authority")


NOTICE = POLICY | {"ins_form_code": "BMC-35"}
BOND = POLICY | {"ins_form_code": "BMC-84", "ins_type_code": "3"}


@pytest.mark.parametrize(
    ("filed", "counts", "says", "empty"),
    [
        (
            [NOTICE | {"effective_date": "20260516"}, NOTICE | {"effective_date": "20100809"}],
            (0, 2),
            "Cover ended on 2026-05-16",
            True,
        ),
        ([NOTICE | {"effective_date": "20261230"}], (0, 1), "Cover ends on 2026-12-30", True),
        (
            [NOTICE | {"effective_date": "20260516"}, BOND],
            (1, 1),
            "Cover ended on 2026-05-16",
            False,
        ),
        (
            [NOTICE | {"effective_date": "20261217"}, POLICY],
            (1, 1),
            "ended one policy on 2026-12-17. A liability filing is also on file",
            False,
        ),
        ([NOTICE | {"effective_date": ""}], (0, 1), "without a readable date", True),
    ],
)
async def test_ended_cover_is_not_shown_as_insurance(settings, filed, counts, says, empty) -> None:
    portal = Portal({AUTHORITY: [HELD], POLICIES: filed})
    result = await _call(settings, portal, {"usdot_number": "900001"}, "carriers.authority")
    data = result.data
    assert (data["insurance_filing_count"], data["cancellation_notice_count"]) == counts
    assert says in data["note"]
    assert ("No active or pending insurance filing" in data["note"]) is empty
    assert len(data["carrier"]["insurance"]) == len(filed)


@pytest.mark.parametrize(
    "options",
    [
        {"state": "TX", "registered_since": "2026-12-01"},
        {"state": "TX", "updated_since": "2026-12-10"},
        {"authority": "household_goods", "registered_since": "2026-12-01"},
    ],
)
async def test_dates_after_the_last_row_are_not_a_zero(settings, options) -> None:
    portal = Portal(total="0")
    result = await _call(settings, portal, {**options, "include_total": True})
    note = result.data["note"]
    assert result.data["total"] is result.page.total is None
    assert "This table cannot answer for 2026-12-" in note
    assert "An empty answer is not a no" in note
    assert "PERGAMON_SOCRATA_APP_TOKEN" in note
    assert "fits every filter" not in note


async def test_recent_dates_say_what_is_missing(settings) -> None:
    options = {"state": "TX", "registered_since": "2026-11-20", "include_total": True}
    result = await _call(settings, Portal(total="0"), options)
    assert result.data["total"] == 0
    assert "misses the last weeks" in result.data["note"]
    old = await _call(settings, Portal(total="0"), options | {"registered_since": "2026-06-01"})
    assert "An empty answer is not a no" not in old.data["note"]

    # Without the last day a recent date is still not a zero, and the search still answers.
    portal = Portal(total="0")
    portal.last_row = {"message": "busy"}
    result = await _call(settings, portal, options)
    assert result.data["data_date"] is result.data["total"] is None
    assert "last day could not be read" in result.data["note"]
    assert "cannot answer for 2026-11-20" in result.data["note"]


async def test_the_last_day_is_read_once_a_day(settings) -> None:
    asked = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        # Text dates do not sort, so whole days are listed, from today back.
        assert "add_date in('25-DEC-26','24-DEC-26'," in request.url.params["$query"]
        return httpx.Response(200, json=LAST_ROW)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = FmcsaCensusAdapter(settings, http)
    days = [await adapter._monthly_end() for _ in range(2)]
    await http.close()
    assert (days, asked) == (["2026-11-27"] * 2, 1)


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("St. Petersburg", {"ST PETERSBURG", "ST. PETERSBURG", "SAINT PETERSBURG"}),
        ("saint louis", {"ST LOUIS", "ST  LOUIS", "ST.LOUIS", "SAINT LOUIS"}),
        ("Ft Worth", {"FORT WORTH", "FT WORTH", "FT. WORTH", "FORTWORTH"}),
        ("Winston Salem", {"WINSTON-SALEM", "WINSTON - SALEM", "WINSTON SALEM"}),
        ("West St Paul", {"W ST PAUL", "WEST SAINT PAUL", "WEST ST. PAUL"}),
        ("O'Fallon", {"O'FALLON", "O''FALLON", "OFALLON", "O FALLON"}),
        ("Austin", {"AUSTIN"}),
        ("--", {"--"}),
    ],
)
def test_one_city_has_many_spellings(typed, found) -> None:
    names = sales_sources._cities(typed)
    assert found <= set(names)
    assert "" not in names


async def test_every_table_is_asked_for_each_spelling(settings) -> None:
    portal = Portal()
    result = await _call(settings, portal, {"state": "MN", "city": "St Paul"})
    ((_, query),) = portal.seen
    assert "`phy_city` in('ST PAUL','ST. PAUL','SAINT PAUL'," in query
    assert "misspelled city is missed" in result.data["note"]
    search = CarrierSearch(state="MN", city="St Paul")
    assert "'SAINT PAUL'" in search.build_soql_where()
    assert "SAINT PAUL" in search.build_duckdb_where()[1]
    row = MOVER | {"phy_city": "O''FALLON"}
    result = await _call(settings, Portal({MONTHLY: [row]}), {"state": "TX"})
    assert "O'FALLON" in result.data["carriers"][0]["address"]


async def test_a_state_search_joins_the_register_directly(settings) -> None:
    """Grouping every active carrier first took 20 to 30 seconds for one state."""
    portal = Portal({MONTHLY: [MOVER], AUTHORITY: [HELD]}, total="1")
    options = {"state": "IL", "authority": "property", "include_total": True, "limit": 5}
    await _call(settings, portal, options)
    page, count = portal.queries(MONTHLY)[:2]
    where = (
        "JOIN @b7hi-urve AS a ON @a.usdot_number=dot_number WHERE `phy_state` = 'IL' AND "
        "@a.op_auth_type='Motor Carrier of Property (Except Household Goods)' "
        "AND @a.op_auth_status='Active'"
    )
    assert page == (
        f"SELECT dot_number {where} GROUP BY dot_number "
        "ORDER BY dot_number::number LIMIT 5 OFFSET 0"
    )
    # A company with two dockets is counted once, so its trucks are added once.
    assert f"{where} GROUP BY dot_number," in count
    assert "|> SELECT count(*) as total," in count
    portal = Portal({MONTHLY: [MOVER], AUTHORITY: [HELD]}, total="1")
    await _call(settings, portal, {**options, "sort_by_trucks": True})
    assert "nbr_power_unit,driver_total,mcs150_date ORDER BY case(" in portal.queries(MONTHLY)[0]


async def test_movers_are_found_by_authority_or_by_name(settings) -> None:
    local = MOVER | {"dot_number": "900008", "carrier_operation": "C"}
    other = MOVER | {"dot_number": "900009", "legal_name": "EXAMPLE FREIGHT", "dba_name": None}
    portal = Portal(
        {MONTHLY: [MOVER, local, other], AUTHORITY: [HELD, HELD | {"usdot_number": "900009"}]}
    )
    result = await _call(settings, portal, {"state": "TX", "movers": True})
    page = portal.queries(MONTHLY)[0]
    assert " LEFT OUTER JOIN (SELECT usdot_number FROM @b7hi-urve WHERE op_auth_type=" in page
    assert (
        "(@a.usdot_number is not null OR (carrier_operation in('B','C') AND "
        "(legal_name like '%MOVING%' OR dba_name like '%MOVING%'"
    ) in page
    found = [(c["mover_evidence"], c["name_says_mover"]) for c in result.data["carriers"]]
    assert found == [
        ("federal household goods authority", True),
        ("name only, works in-state", True),
        ("federal household goods authority", False),
    ]
    assert "found by their name" in result.data["note"]
    for bad in ({}, {"state": "TX", "authority": "property"}, {"state": "TX", "cargo": "coal"}):
        with pytest.raises(ValidationError):
            CarrierSearch(movers=True, **bad)


async def test_totals_add_up_a_trade_name(settings) -> None:
    sums = {"total": "9", "names": "8", "trucks": "70", "doubtful": "1", "old": "3"}
    counted: list[str] = []

    class Summed(Portal):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if " as total" in (query := request.url.params["$query"]):
                counted.append(query)
                return httpx.Response(200, json=[sums | {"phrase": "5", "phrase_trucks": "60"}])
            return super().__call__(request)

    options = {"name": "Example Van Lines", "include_total": True, "sort_by_trucks": True}
    result = await _call(settings, Summed({MONTHLY: [MOVER]}), options)
    assert "sum(case((legal_name like '%EXAMPLE VAN LINES%'" in counted[0]
    data = result.data
    assert (data["total"], data["trucks_total"], data["separate_legal_names"]) == (9, 70, 8)
    assert (data["companies_with_the_whole_name"], data["their_trucks"]) == (5, 60)
    assert data["doubtful_counts_left_out"] == 1
    assert "5 companies carry the whole name, with 60 power units together" in data["note"]
    assert "3 of all matches last filed" in data["note"]


def test_any_of_several_name_words_fits() -> None:
    search = CarrierSearch(any_name=["septic", "o'neal drain"])
    assert (
        "(legal_name like '%SEPTIC%' OR dba_name like '%SEPTIC%' OR legal_name like '%O''NEAL"
    ) in search.build_monthly_where()
    assert "contains(upper(`legal_name`),'O''NEAL DRAIN')" in search.build_soql_where()
    where, bound = search.build_duckdb_where()
    assert where.count("?") == len(bound)
    assert bound[-4:] == ["septic", "septic", "o'neal drain", "o'neal drain"]


@pytest.mark.parametrize("status", [401, 403])
async def test_a_wrong_token_is_named(settings, status) -> None:
    portal = Portal({MONTHLY: [MOVER]}, status={FULL_WITH_TOKEN: status})
    result = await _call(_with_token(settings), portal, {"state": "TX"})
    assert f"HTTP {status}" in result.data["note"]
    assert "Check PERGAMON_SOCRATA_APP_TOKEN" in result.data["note"]
    assert "free-token" not in result.model_dump_json()
    portal = Portal({MONTHLY: [MOVER]}, status={FULL_WITH_TOKEN: 429})
    result = await _call(_with_token(settings), portal, {"state": "TX"})
    assert "wrong app token" not in result.data["note"]


async def test_a_wait_asked_for_by_the_portal_is_passed_on(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(429, headers={"retry-after": "60"}, json={})

    with pytest.raises(UpstreamRateLimited, match="wait of 60 seconds.*both on it") as caught:
        await _call(_with_token(settings), handler, {"state": "TX"})
    assert caught.value.headers["Retry-After"] == "60"
    with pytest.raises(UpstreamRateLimited, match="cargo is only") as caught:
        await _call(_with_token(settings), handler, {"state": "TX", "cargo": "garbage"})
    assert caught.value.headers["Retry-After"] == "60"


async def test_a_slow_portal_has_one_time_limit(settings, monkeypatch) -> None:
    monkeypatch.setattr(sales_sources, "_MONTHLY_READ_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=[])

    async with asyncio.timeout(2):
        with pytest.raises(UpstreamError, match="add a state or a city"):
            await _call(settings, slow, {"min_trucks": 5})
        with pytest.raises(UpstreamError, match="in time. Ask again$") as caught:
            await _call(settings, slow, {"usdot_number": "900001"}, "carriers.authority")
    assert "include_total" not in caught.value.message


@pytest.mark.parametrize(
    ("trucks", "drivers", "doubtful"),
    [
        (599_994, 99_999, True),
        (399_997, 99_999, True),
        (100_000, 100_004, True),
        (1, 105_000, True),
        (200_000, None, True),
        # The two largest real fleets, and a delivery company with more drivers than trucks.
        (138_481, 129_131, False),
        (112_321, 128_806, False),
        (15_259, 42_486, False),
        (12, None, False),
    ],
)
def test_filler_numbers_carry_a_warning(trucks, drivers, doubtful) -> None:
    assert (sales_sources._count_warning(trucks, drivers) is not None) is doubtful
