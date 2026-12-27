"""The company lists of Texas and Iowa. Every company and person here is made up."""

from __future__ import annotations

import csv
import io
import zipfile
from typing import Any

import httpx
import pytest
from conftest import call_adapter

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import state_company_files as files
from pergamon.providers.state_companies import build_adapters

SEARCH, GET, PEOPLE = "companies.search", "companies.get", "principals.search"
TEXAS = {
    "taxpayer_number": "32000000001",
    "taxpayer_name": "MADE UP BROTHERS PLUMBING, LLC",
    "taxpayer_address": "1 EXAMPLE RD",
    "taxpayer_city": "WACO",
    "taxpayer_state": "TX",
    "taxpayer_zip": "76701",
    "taxpayer_county_code": "161",
    "taxpayer_organizational_type": "CL",
    "record_type_code": "U",
    "responsibility_beginning_date": "2019-05-01T00:00:00.000",
    "secretary_of_state_sos_or_coa_file_number": "0800000001",
    "sos_charter_date": "2019-05-01T00:00:00.000",
    "sos_status_date": "2019-05-01T00:00:00.000",
    "sos_status_code": "A",
    "right_to_transact_business_code": "A\n",
    "_621111": "238220",
}


def iowa_row(number: str, name: str, kind: str, day: str, **over: str) -> dict[str, str]:
    row = dict.fromkeys([*files.IOWA_COLUMNS, "ra_location"], "")
    return row | {
        "corp_number": number,
        "legal_name": name,
        "corporation_type": kind,
        "effective_date": day,
        "registered_agent": "PAT EXAMPLE",
        "ra_address_1": "2 SAMPLE ST",
        "ra_city": "AMES",
        "ra_state": "IA",
        "ra_zip": "50010",
        "ho_address_1": "3 SAMPLE ST",
        "ho_city": "DES MOINES",
        "ho_state": "IA",
        "ho_zip": "50309",
        "ho_country": "USA",
        **over,
    }


def iowa_zip(rows: list[dict[str, str]]) -> bytes:
    text = io.StringIO()
    writer = csv.DictWriter(text, [*rows[0]])
    writer.writeheader()
    writer.writerows(rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(zipfile.ZipInfo("list.csv", (2026, 12, 26, 1, 2, 4)), text.getvalue())
    return out.getvalue()


IOWA = iowa_zip(
    [
        iowa_row("11", "MADE UP BROS. CONSTR., INC.", "10 - DOMESTIC PROFIT", "2001-02-03"),
        iowa_row(
            "12",
            "ELSEWHERE LLC",
            "35 - FOREIGN LIMITED LIABILITY COMPANY",
            "2024-02-03",
            ho_city="",
        ),
        iowa_row("13", "SAMPLE CHURCH", "22 - REVISED DOMESTIC NON-PROFIT", "1990-01-01"),
    ]
)


@pytest.fixture(autouse=True)
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "_IOWA_LEAST", 2)


async def ask(handler: Any, capability: str, **options: Any) -> Any:
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def texas(asked: list[str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.texas.gov"
        soql = request.url.params["$query"]
        asked.append(soql)
        if soql.startswith("select *"):
            return httpx.Response(200, json=[TEXAS])
        if "count(" in soql:
            return httpx.Response(200, json=[{"total": "1"}])
        name = {"id": TEXAS["taxpayer_number"], "name": TEXAS["taxpayer_name"]}
        other = {"id": "32000000002", "name": "MADE UP BROWN PLUMBING LLC"}
        return httpx.Response(200, json=[name, other] if " like " in soql else [name])

    return handler


async def test_texas_gives_standing_and_the_formation_date() -> None:
    asked: list[str] = []
    result = await ask(texas(asked), SEARCH, state="TX", name="Made-Up Bros. Plumbing")
    (company,) = result.data["companies"]
    assert (company["status"], company["charter_status"]) == ("Active", "Active")
    assert (company["registered"], company["county"]) == ("2019-05-01", "McLennan")
    assert company["naics_code"] == "238220"
    assert company["name_match"] == "same_but_ending_or_short_form"
    assert "not the register of the Secretary of State" in result.data["missing_by_state"]["TX"]


async def test_texas_filters_use_the_codes_of_the_comptroller() -> None:
    asked: list[str] = []
    await ask(
        texas(asked),
        SEARCH,
        state="TX",
        county="McLennan County",
        business_type="llc",
        formed_in="elsewhere",
        status="delinquent",
        registered_from="2026-01-01",
    )
    soql = next(one for one in asked if "count(" in one)
    assert "taxpayer_county_code in (161)" in soql
    assert "like 'N%'" in soql and "'CI'" in soql and "'CL'" not in soql
    assert "coalesce(sos_charter_date,responsibility_beginning_date) >= '2026-01-01'" in soql


async def test_iowa_is_searched_in_its_file() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == files.IOWA_HOST
        return httpx.Response(200, content=IOWA, headers={"content-type": "application/zip"})

    found = await ask(handler, SEARCH, state="IA", name="Made Up Brothers Construction")
    (company,) = found.data["companies"]
    assert (company["business_id"], company["registered"]) == ("11", "2001-02-03")
    assert company["agents"][0]["name"] == "PAT EXAMPLE"
    assert found.data["tables_updated"] == {"idh-be.iowa.gov/554": "2026-12-26"}
    for options, ids in (
        ({"business_type": "corporation"}, ["11"]),
        ({"business_type": "nonprofit"}, ["13"]),
        ({"formed_in": "elsewhere"}, ["12"]),
        ({"city": "Des Moines", "registered_to": "2000-01-01"}, ["13"]),
        ({"street": "2 Sample Street"}, ["12", "11", "13"]),
    ):
        found = await ask(handler, SEARCH, state="IA", **options)
        assert [row["business_id"] for row in found.data["companies"]] == ids
    agent = await ask(handler, PEOPLE, state="IA", name="Pat Example")
    assert agent.data["total"] == 3 and agent.data["people"][0]["role"] == "agent"
    one = await ask(handler, GET, state="IA", business_id="12")
    assert one.data["company"]["business_type"] == "FOREIGN LIMITED LIABILITY COMPANY"
    with pytest.raises(ResourceNotFound, match="active companies only"):
        await ask(handler, GET, state="IA", business_id="99")


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Checking your browser</html>",
        iowa_zip([{"number": "1", "name": "A"}]),
        iowa_zip([iowa_row("11", "ONLY ONE", "10 - DOMESTIC PROFIT", "2001-02-03")]),
    ],
)
async def test_another_iowa_file_is_no_empty_list(content: bytes) -> None:
    with pytest.raises(UpstreamError, match="Iowa company list"):
        await ask(
            lambda request: httpx.Response(200, content=content), SEARCH, state="IA", name="Sample"
        )


async def test_what_the_lists_cannot_answer_is_said() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no call is needed")

    for options, state, reason in (
        ({"status": "closed"}, "TX", "leaves out closed"),
        ({"business_type": "trade_name"}, "TX", "each county"),
        ({"county": "Polk"}, "IA", "no county"),
        ({"status": "closed"}, "IA", "active companies only"),
    ):
        found = await ask(handler, SEARCH, state=state, **options)
        assert reason in found.data["not_searched"][state]
    people = await ask(handler, PEOPLE, state="TX", name="Pat Example")
    assert "names no owner" in people.data["not_searched"]["TX"]


async def test_an_iowa_file_that_unpacks_too_far_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(files, "_IOWA_UNPACKED", 50)
    packed = iowa_zip([iowa_row("11", "ONLY ONE", "10 - DOMESTIC PROFIT", "2001-02-03")])
    with pytest.raises(UpstreamError, match="Iowa company list"):
        files.parse_iowa(packed)
