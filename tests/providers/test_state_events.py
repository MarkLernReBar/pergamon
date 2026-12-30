from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers import state_events as module
from pergamon.providers.state_events import EventSearch, build_adapters

EVENTS = "events.search"
NY_FILINGS, NY_MERGED, NY_ACTIVE = "63wc-4exh", "dnbf-xifz", "n9v6-gdp6"
CO_HISTORY, CO_COMPANIES = "casm-dbbj", "4ykn-tg5h"
CT_FILINGS, CT_COMPANIES = "ah3s-bes7", "n7gp-d28j"
MERGER, CLOSED = "CERTIFICATE OF MERGER", "CERTIFICATE OF DISSOLUTION-CANCELLATION"


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Clock:
        return cls(2026, 12, 25, 12, tzinfo=tz or UTC)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "datetime", Clock)


def ny(number: str, film: str, name: str, document: str = MERGER, **over: Any) -> dict[str, Any]:
    row = {
        "corpid_num": number,
        "film_num": film,
        "date_filed": "2026-12-20T00:00:00.000",
        "eff_date": "2026-12-31T00:00:00.000",
        "entitytype": "DOMESTIC LIMITED LIABILITY COMPANY",
        "documenttype": document,
        "corp_name": name,
        "cnty_prin_ofc": "Kings",
        "juris": "NY",
        **over,
    }
    return {name: value for name, value in row.items() if value}


def co(number: str, filing: str, document: str = "Statement of Merger", **over: Any) -> dict:
    return {
        "entityid": number,
        "transactionid": filing,
        "historydes": document,
        "receiveddate": "2026-12-19T10:11:12.000",
        "effectivedate": "2026-12-19T10:11:12.000",
        **over,
    }


def co_company(number: str, name: str, **over: Any) -> dict[str, Any]:
    return {
        "entityid": number,
        "entityname": name,
        "entitystatus": "Good Standing",
        "entitytype": "DLLC",
        "entityformdate": "2020-01-02T00:00:00.000",
        "principaladdress1": "1 Example St",
        "principalcity": "Denver",
        "principalstate": "CO",
        "principalzipcode": "80202",
        "jurisdictonofformation": "CO",
        **over,
    }


def ct(account: str, filing: str, kind: str, document: str) -> dict[str, Any]:
    return {
        "account": account,
        "name": filing,
        "filing_date": "2026-12-18T00:00:00.000",
        "type": kind,
        "filing_type": document,
    }


TABLES: dict[str, list[dict[str, Any]]] = {
    NY_FILINGS: [
        ny("11", "f1", "OAK SERVICES INC."),
        ny("12", "f1", "BIRCH SERVICES LLC"),
        ny("", "f1", "ELM OF OHIO, INC.", entitytype="UNAUTHORIZED FOREIGN BUSINESS CORPORATION"),
        ny("13", "f2", "PINE CLEANING CORP."),
        ny("14", "f2", "PINE CLEANING, LLC"),
        ny("15", "f3", "MAPLE FOODS LLC", CLOSED, date_filed="2026-12-22T00:00:00.000"),
    ],
    NY_MERGED: [
        {"corpid_num": "12", "film_num": "f1", "corp_name": "BIRCH SERVICES LLC"},
        {"corpid_num": "13", "film_num": "f2", "corp_name": "PINE CLEANING CORP."},
    ],
    NY_ACTIVE: [
        {
            "dos_id": "11",
            "current_entity_name": "OAK HOLDINGS INC.",
            "initial_dos_filing_date": "1999-01-05T00:00:00.000",
            "county": "Kings",
            "entity_type": "DOMESTIC BUSINESS CORPORATION",
            "location_address_1": "2 Sample Ave",
            "location_city": "Brooklyn",
            "location_state": "NY",
            "location_zip": "11201",
        }
    ],
    CO_HISTORY: [
        co("201", "m1", comment="Entity Id: 202, CEDAR LAND, LLC merged"),
        co("202", "m1", comment="Merged to CEDAR FARMS, LLC"),
        co("201", "m1", name="Cedar Market"),
        co("203", "m1", comment="Acquired By Merger"),
        co("204", "m2", comment="SPRUCE INC. merged", name="SPRUCE INC."),
        co("205", "m3", comment="Merged to WILLOW OF DELAWARE, INC."),
        co("206", "d1", "Dissolve a Limited Liability Company"),
        co("207", "d2", "Dissolve a Limited Liability Company"),
        co("208", "a1", "Apply for Foreign Entity Authority To transact business in Colorado"),
    ],
    CO_COMPANIES: [
        co_company("201", "CEDAR FARMS, LLC"),
        co_company("202", "CEDAR LAND, LLC", entitystatus="Merged"),
        co_company("204", "SPRUCE LLC", principalcity="Boulder"),
        co_company("205", "WILLOW LLC", entitystatus="Merged"),
        co_company("206", "ASPEN CAFE LLC, Dissolved December 19, 2026"),
        co_company("207", "BIRCH CAFE LLC", principalcity="Pueblo"),
        co_company("208", "HOLLY INC.", entitytype="FPC", jurisdictonofformation="FL"),
    ],
    CT_FILINGS: [
        ct("k1", "BF-1", "Merger", "Certificate of Merger"),
        ct("k2", "BF-2", "Merger", "Certificate of Merger"),
        ct("k3", "BF-3", "Merger", "Certificate of Merger"),
        ct("k1", "BF-4", "Administrative Dissolution", "Certificate of Dissolution/Revocation"),
        ct("k1", "BF-5", "Administrative Dissolution", "Notice of Intent to Dissolve/Revoke"),
    ],
    CT_COMPANIES: [
        {"id": "k1", "name": "ROSE LLC", "accountnumber": "0001", "status": "Active"},
        {
            "id": "k2",
            "name": "TULIP, INC.",
            "accountnumber": "0002",
            "status": "Merged",
            "billingcity": "Hartford",
            "business_email_address": "office@example.com",
        },
    ],
}
KEYS = {NY_ACTIVE: "dos_id", CO_COMPANIES: "entityid", CT_COMPANIES: "id"}


class Portals:
    """Answers the few query shapes of the module from the rows above."""

    def __init__(self, **tables: Any) -> None:
        self.queries: list[tuple[str, str]] = []
        self.tables = TABLES | {name.replace("_", "-"): rows for name, rows in tables.items()}
        self.fail: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        table = request.url.path.split("/")[-1].removesuffix(".json")
        soql = request.url.params["$query"]
        self.queries.append((table, soql))
        if table in self.fail:
            return self.fail[table]
        rows = [dict(row) for row in self.tables.get(table, []) if self._fits(row, soql)]
        if "count(*)" in soql:
            rows = [{"total": str(len(rows))}]
        elif " as id" in soql:
            named = [(row["entityid"], row["entityname"]) for row in rows]
            rows = [{"id": number, "name": name} for number, name in named]
        most = re.search(r"limit (\d+)$", soql)
        return httpx.Response(
            200,
            json=rows[: int(most[1])] if most else rows,
            headers={"last-modified": "Thu, 24 Dec 2026 10:00:00 GMT"},
        )

    @staticmethod
    def _fits(row: dict[str, Any], soql: str) -> bool:
        for column, values in re.findall(r"(?<![\w(])(\w+) in \(((?:'(?:[^']|'')*',?)+)\)", soql):
            if str(row.get(column, "")) not in re.findall(r"'((?:[^']|'')*)'", values):
                return False
        for column, value in re.findall(r"(?<![!\w])(\w+) = '([^']*)'", soql):
            if row.get(column) != value:
                return False
        for column, value in re.findall(r"(\w+) != '([^']*)'", soql):
            if row.get(column) == value:
                return False
        cities = re.search(r"principalcity.*? in \('(\w+)'", soql)
        if cities and row.get("principalcity", "").upper() != cities[1]:
            return False
        homes = re.search(r"upper\((juris\w*|formation_place)\) in \('(\w+)'", soql)
        if homes and row.get(homes[1]) != homes[2]:
            return False
        day = re.search(r"(\w+) >= '([\d-]+)'", soql)
        return not day or str(row.get(day[1])) >= day[2]


async def ask(portals: Portals, settings: Settings, **options: Any) -> Any:
    gateway = HttpGateway(settings, transport=httpx.MockTransport(portals), resolve_dns=False)
    (adapter,) = build_adapters(settings, gateway)
    try:
        return await call_adapter(adapter, EVENTS, options)
    finally:
        await gateway.close()


async def test_new_york_merger_tells_who_stays(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="merger", state="new york")
    second, first = result.data["events"]
    assert first["filing_number"] == "f1"
    assert first["surviving_company"]["name"] == "OAK HOLDINGS INC."
    assert first["surviving_company"]["name_in_filing"] == "OAK SERVICES INC."
    assert first["surviving_company"]["address"] == "2 Sample Ave, Brooklyn, NY, 11201"
    assert [one["name"] for one in first["merged_companies"]] == ["BIRCH SERVICES LLC"]
    # No table gives the role of a party without a number.
    assert [one["name"] for one in first["other_parties"]] == ["ELM OF OHIO, INC."]
    assert "same_name" not in first
    assert first["filed"] == "2026-12-20"
    assert first["effective"] == "2026-12-31"
    assert first["takes_effect_later"] is True
    assert first["source_url"] == "https://data.ny.gov/resource/63wc-4exh.json?film_num=f1"
    assert second["same_name"] is True
    assert second["surviving_company"]["name"] == "PINE CLEANING, LLC"
    assert result.data["total"] == 2
    assert result.data["tables_updated"]["data.ny.gov/63wc-4exh"] == "2026-12-24"
    assert "https://data.ny.gov/d/63wc-4exh" in result.source_urls
    assert result.primitives[0].kind == "filing"


async def test_mergers_of_one_name_can_be_left_out(settings: Settings) -> None:
    portals = Portals()
    result = await ask(portals, settings, event="merger", state=["NY", "CO"], different_names=True)
    assert [one["filing_number"] for one in result.data["events"]] == ["f1", "m3", "m2", "m1"]
    assert f"date_filed >= '{date(2026, 11, 25)}'" in portals.queries[0][1]


async def test_a_name_finds_either_side_of_a_merger(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="merger", name="Birch Services", state="NY")
    (one,) = result.data["events"]
    assert one["surviving_company"]["business_id"] == "11"
    result = await ask(Portals(), settings, event="merger", name="Willow of Delaware", state="CO")
    (one,) = result.data["events"]
    assert one["surviving_company"] == {"name": "WILLOW OF DELAWARE, INC."}


async def test_colorado_merger_reads_the_comment(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="merger", state="CO", city="Denver")
    one = next(row for row in result.data["events"] if row["filing_number"] == "m1")
    assert one["surviving_company"]["name"] == "CEDAR FARMS, LLC"
    assert one["surviving_company"]["business_id"] == "201"
    (ended,) = one["merged_companies"]
    assert ended["name"] == "CEDAR LAND, LLC"
    assert ended["status"] == "Merged"
    assert one["trade_names_acquired"] == ["Cedar Market"]
    assert "m2" not in {row["filing_number"] for row in result.data["events"]}
    result = await ask(Portals(), settings, event="merger", state="CO", city="Boulder")
    (one,) = result.data["events"]
    assert one["merged_companies"] == [{"name": "SPRUCE INC."}]
    assert one["same_name"] is True
    assert "trade_names_acquired" not in one


async def test_connecticut_merger_says_what_is_missing(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="merger", state="CT")
    by_filing = {one["filing_number"]: one for one in result.data["events"]}
    assert "ended in the merger" in by_filing["BF-2"]["other_party"]
    assert by_filing["BF-2"]["company"]["email"] == "office@example.com"
    assert "not marked as merged" in by_filing["BF-1"]["other_party"]
    assert by_filing["BF-3"]["company"] == {"registry_key": "k3"}
    assert "other party is only in the filed paper" in result.data["missing_by_state"]["CT"]


async def test_dissolutions_page_over_the_states(settings: Settings) -> None:
    portals = Portals()
    result = await ask(portals, settings, event="dissolution", limit=2)
    assert [one["filing_number"] for one in result.data["events"]] == ["f3", "d2"]
    assert result.data["events"][0]["company"]["name"] == "MAPLE FOODS LLC"
    assert result.data["total"] == 3
    assert result.page.next_cursor == "2"
    last = await ask(portals, settings, event="dissolution", limit=2, offset=2)
    (one,) = last.data["events"]
    assert one["company"]["name"] == "ASPEN CAFE LLC"
    assert one["company"]["status_since"] == "2026-12-19"
    assert last.page.next_cursor is None


async def test_closings_by_the_state(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="dissolution", closed_by="state")
    assert [one["filing_number"] for one in result.data["events"]] == ["BF-4"]
    assert "delinquent" in result.data["not_searched"]["CO"]


async def test_companies_from_one_home_state(settings: Settings) -> None:
    result = await ask(Portals(), settings, event="entered_state", state="CO", home_state="florida")
    (one,) = result.data["events"]
    assert one["company"]["name"] == "HOLLY INC."
    assert one["company"]["formation_place"] == "Florida"
    result = await ask(Portals(), settings, event="entered_state", state="CO", home_state="TX")
    assert result.data["events"] == []
    assert result.data["total"] == 0
    assert "No event fits." in result.data["note"]


async def test_places_go_to_the_states_that_have_them(settings: Settings) -> None:
    portals = Portals()
    result = await ask(portals, settings, event="dissolution", city="Denver")
    assert [one["filing_number"] for one in result.data["events"]] == ["d1"]
    assert "Set county instead" in result.data["not_searched"]["NY"]
    assert not any(table == NY_FILINGS for table, _ in portals.queries)
    result = await ask(portals, settings, event="dissolution", county="Kings", state="CT")
    assert result.data["events"] == []
    assert result.data["total"] is None
    assert "No register can answer this" in result.data["note"]


async def test_one_state_that_fails_is_named(settings: Settings) -> None:
    portals = Portals()
    portals.fail[CT_FILINGS] = httpx.Response(429, headers={"Retry-After": "90"})
    result = await ask(portals, settings, event="dissolution")
    assert "Connecticut did not answer" in result.data["not_searched"]["CT"]
    assert result.data["total"] is None
    with pytest.raises(UpstreamRateLimited):
        await ask(portals, settings, event="dissolution", state="CT")


@pytest.mark.parametrize("state", ["NY", "CO", "CT"])
async def test_a_foreign_reply_is_no_empty_list(settings: Settings, state: str) -> None:
    table = {"NY": NY_FILINGS, "CO": CO_HISTORY, "CT": CT_FILINGS}[state]
    for body in ([{"message": "moved"}], {"error": "gone"}):
        portals = Portals()
        portals.fail[table] = httpx.Response(200, json=body)
        with pytest.raises(UpstreamError):
            await ask(portals, settings, event="merger", state=state)


async def test_too_many_events_give_no_total(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_MAX_CHECKED", 1)
    result = await ask(Portals(), settings, event="dissolution", state="CO", city="Denver")
    assert result.data["total"] is None
    assert "Use a shorter time" in result.data["note"]


def test_options_are_checked() -> None:
    for bad in (
        {},
        {"event": "sale"},
        {"event": "merger", "state": "OR"},
        {"event": "merger", "home_state": "Atlantis"},
        {"event": "merger", "filed_from": "2026-12-01", "filed_to": "2026-11-01"},
        {"event": "merger", "city": "80202"},
    ):
        with pytest.raises(ValidationError):
            EventSearch.model_validate(bad)
