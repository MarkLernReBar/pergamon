"""OSHA inspections. Field names follow the published field list and every row is made up."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
)
from pergamon.http import HttpGateway
from pergamon.providers import osha_enforcement as osha

KEY = "made-up-key"
VISIT = {
    "activity_nr": 700000001, "estab_name": "ACME ROOFING LLC", "site_address": "1 MAIN ST",
    "site_city": "DAYTON", "site_state": "OH", "site_zip": "45402", "owner_type": "A",
    "safety_hlth": "S", "naics_code": "238160", "sic_code": None, "insp_type": "H",
    "insp_scope": "B", "nr_in_estab": "12", "open_date": "2026-03-02T00:00:00",
    "close_case_date": None,
}  # fmt: skip


def cited(citation: str, kind: str, fine: str | None, **more) -> dict:
    return {
        "activity_nr": 700000001, "citation_id": citation, "delete_flag": None,
        "standard": "19260501 B13", "viol_type": kind, "issuance_date": "2026-04-01T00:00:00",
        "abate_date": None, "current_penalty": fine, "initial_penalty": "9000.00",
        "contest_date": None, "final_order_date": None, "nr_instances": 1, "nr_exposed": 3, **more,
    }  # fmt: skip


VIOLATIONS = [
    cited("01002", "O", None),
    cited("01001", "S", "4500.50"),
    cited("01003", "S", "100.00", delete_flag="X"),
]


def reader(settings, *, visits=None, violations=None, status=200, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "apiprod.dol.gov"
        assert request.url.params["X-API-KEY"] == KEY
        if seen is not None:
            seen.append((request.url.path, dict(request.url.params)))
        if status != 200:
            return httpx.Response(status)
        given, usual = (
            (visits, [VISIT]) if "/inspection/" in request.url.path else (violations, VIOLATIONS)
        )
        rows = usual if given is None else given
        return httpx.Response(200, json={"data": rows}) if rows else httpx.Response(204)

    keyed = settings.model_copy(update={"dol_api_key": KEY})
    gateway = HttpGateway(keyed, transport=httpx.MockTransport(handler), resolve_dns=False)
    return osha.OshaEnforcementAdapter(keyed, gateway)


async def test_search_adds_up_the_fines_of_each_inspection(settings) -> None:
    seen: list = []
    result = await call_adapter(
        reader(settings, seen=seen),
        "inspections.search",
        {
            "company": "Acme Roofing",
            "state": "oh",
            "naics": "238",
            "opened_from": "2026-01-01",
            "opened_to": "2026-12-31",
            "limit": 1,
        },
    )
    row = result.data["inspections"][0]
    assert (row["company"], row["violations"], row["fines_usd"]) == ("ACME ROOFING LLC", 2, 4500.5)
    assert row["first_fines_usd"] == 18_000
    assert row["violations_by_type"] == {"other_than_serious": 1, "serious": 1}
    assert (row["reason"], row["scope"], row["opened"]) == ("planned", "partial", "2026-03-02")
    assert result.data["more_may_follow"] is True
    assert result.page.next_cursor == "1"
    where = json.loads(seen[0][1]["filter_object"])["and"]
    assert {"field": "naics_code", "operator": "like", "value": "238%"} in where
    assert {"field": "open_date", "operator": "gt", "value": "2025-12-31"} in where
    assert {"field": "open_date", "operator": "lt", "value": "2027-01-01"} in where
    assert [f["value"] for f in where[0]["or"]] == ["%ACME%", "%Acme%", "%acme%"]
    assert json.loads(seen[1][1]["filter_object"])["value"] == ["700000001"]


async def test_the_key_stays_out_of_the_answer(settings) -> None:
    result = await call_adapter(reader(settings), "inspections.search", {"state": "OH"})
    assert KEY not in result.model_dump_json()


async def test_one_inspection_lists_each_violation(settings) -> None:
    result = await call_adapter(
        reader(settings), "inspections.get", {"inspection_number": "700000001"}
    )
    first = result.data["violations"][0]
    assert (first["citation"], first["type"], first["fine_usd"]) == ("01001", "serious", 4500.5)
    assert first["rule"] == "29 CFR 1926.501"
    assert result.data["inspection"]["violations"] == 2


@pytest.mark.parametrize(
    ("standard", "expected"),
    [
        ("19101030 G02 IIA", "29 CFR 1910.1030"),
        ("19040029 B03", "29 CFR 1904.29"),
        ("5A0001", "OSH Act section 5(a)(1), general duty clause"),
        ("STATE 12", None),
        (None, None),
    ],
)
def test_rule_names(standard, expected) -> None:
    assert osha.rule(standard) == expected


async def test_no_inspection_is_an_empty_answer(settings) -> None:
    adapter = reader(settings, visits=[])
    result = await call_adapter(adapter, "inspections.search", {"company": "nobody"})
    assert result.data["inspections"] == []
    assert result.page.next_cursor is None
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "inspections.get", {"inspection_number": "1"})


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        ({"visits": [{"id": 1}]}, UpstreamError, "changed its OSHA table"),
        ({"visits": [VISIT | {"site_state": "TX"}]}, UpstreamError, "did not apply"),
        (
            {"violations": [cited("1", "S", "1") | {"activity_nr": 5}]},
            UpstreamError,
            "did not apply",
        ),
        ({"violations": [cited("1", "S", "lots")]}, UpstreamError, "not a number"),
        ({"status": 401}, InvalidOptions, "refused the key"),
        ({"status": 500}, UpstreamError, "500"),
    ],
)
async def test_a_foreign_reply_is_an_error(settings, changes, error, message) -> None:
    with pytest.raises(error, match=message):
        await call_adapter(reader(settings, **changes), "inspections.search", {"state": "OH"})


async def test_a_missing_key_says_where_to_get_one(settings) -> None:
    adapter = osha.OshaEnforcementAdapter(settings, HttpGateway(settings, resolve_dns=False))
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_DOL_API_KEY"):
        adapter.check_configuration()


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"company": "--"},
        {"state": "OH", "naics": "2381609"},
        {"state": "OH", "opened_from": "2026-02-01", "opened_to": "2026-01-01"},
    ],
)
def test_bad_options_stop_before_the_network(options) -> None:
    with pytest.raises(ValidationError):
        osha.InspectionSearch.model_validate(options)
