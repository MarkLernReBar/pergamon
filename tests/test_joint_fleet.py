"""X3: a fleet count keeps its kind of vehicle, and whether it is owned or leased.

FMCSA's register holds a total of trucks, and apart from it a count for each kind of vehicle the
company owns, leases for a term or leases for a trip. Only the last ones can prove how many
straight trucks a company owns. The monthly table and the SAFER page hold neither.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pergamon import research
from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import sales_sources
from pergamon.providers.lakehouse import FMCSA_EQUIPMENT, FMCSA_FLEET_COLUMNS, import_fmcsa_fleets
from pergamon.providers.lakehouse import build_adapters as build_local_files
from pergamon.providers.nonapi import FmcsaSaferAdapter
from pergamon.providers.sales_sources import CarrierSearch, FmcsaCensusAdapter, OpenDataFinder
from pergamon.providers.table_query import row_matches
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research, _compact

FULL = "/api/v3/views/az4n-8mr2/query.json"
NOT_GIVEN = ["total_trucks", "straight_trucks", "buses", "equipment"]
BLANK = {"owned": None, "term_leased": None, "trip_leased": None}


def _row(number: int, name: str, **cells: str) -> dict[str, str]:
    """A row as the register sends it. Every number is text and a blank cell is left out."""
    return {
        "dot_number": str(number),
        "legal_name": name,
        "phy_state": "OH",
        "status_code": "A",
        "hm_ind": "N",
        "mcs150_date": "20260809 0000",
        "truck_units": "0",
        **cells,
    }


BUSES = _row(1, "EXAMPLE COACH LINES", power_units="30", bus_units="30", owncoach="30")
MOSTLY_LEASED = _row(
    2, "EXAMPLE LEASING HAULERS", power_units="30", truck_units="30", owntruck="4", trmtruck="26"
)
UNSPECIFIED = _row(3, "EXAMPLE FREIGHT", power_units="22", truck_units="22")
OWNER = _row(4, "EXAMPLE CARTAGE", power_units="28", truck_units="28", owntruck="28")
TRACTORS = _row(5, "EXAMPLE LINEHAUL", power_units="25", truck_units="25", owntract="25")
MATRIX = [BUSES, MOSTLY_LEASED, UNSPECIFIED, OWNER, TRACTORS]


@asynccontextmanager
async def _gateway(
    settings: Settings, handler: Callable[[httpx.Request], httpx.Response]
) -> AsyncIterator[Gateway]:
    """The real gateway with its cache, so that the same call can be asked twice."""
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapters = [
        FmcsaCensusAdapter(settings, http),
        FmcsaSaferAdapter(http),
        OpenDataFinder(settings, http),
        *build_local_files(settings.lakehouse_dir),
    ]
    try:
        yield Gateway(
            settings=settings, registry=ProviderRegistry(adapters), http=http, cache=MemoryCache()
        )
    finally:
        await http.close()


async def _ask(
    gateway: Gateway,
    options: dict[str, object],
    provider: str = "fmcsa-fleets",
    capability: str = "carriers.search",
) -> ExecuteResponse:
    request = ExecuteRequest(provider=provider, capability=capability, options=options)
    return await gateway.execute(request, request_id="test")


async def _call(
    settings: Settings,
    handler: Callable[[httpx.Request], httpx.Response],
    options: dict[str, object],
    *,
    provider: str = "fmcsa-fleets",
    capability: str = "carriers.search",
) -> ExecuteResponse:
    async with _gateway(settings, handler) as gateway:
        return await _ask(gateway, options, provider, capability)


def _register(rows: list[dict[str, str]], seen: list[str] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == FULL
        if seen is not None:
            seen.append(json.loads(request.content)["query"])
        return httpx.Response(
            200, json=rows, headers={"last-modified": "Fri, 25 Dec 2026 06:10:38 GMT"}
        )

    return handler


@pytest.fixture
def token(settings: Settings) -> Settings:
    return settings.model_copy(update={"socrata_app_token": "free-token"})


def _import(folder: Path, rows: list[dict[str, str]], *, without: tuple[str, ...] = ()) -> Path:
    columns = [column for column in FMCSA_FLEET_COLUMNS if column not in without]
    lines = [",".join(columns).upper()]
    lines += [",".join(row.get(column, "") for column in columns) for row in rows]
    folder.mkdir(exist_ok=True)
    (folder / "census.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    import_fmcsa_fleets(folder / "census.csv", folder / "store")
    return folder / "store"


def _offline(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"Contacted {request.url}")


# ------------------------------------------------------------------ what a row says


@pytest.mark.parametrize(
    ("row", "total", "straight", "owned", "term", "buses"),
    [
        (BUSES, 0, None, None, None, 30),
        (MOSTLY_LEASED, 30, 30, 4, 26, None),
        (UNSPECIFIED, 22, None, None, None, None),
        (OWNER, 28, 28, 28, None, None),
        (TRACTORS, 25, None, None, None, None),
    ],
    ids=["30 buses", "4 owned and 26 leased", "22 unspecified", "28 owned", "25 tractors"],
)
async def test_x3_a_row_keeps_kind_and_ownership_apart(
    token, row, total, straight, owned, term, buses
) -> None:
    seen: list[str] = []
    result = await _call(token, _register([row], seen), {"state": "OH"})
    (carrier,) = result.data["carriers"]
    assert carrier["total_trucks"] == total
    assert carrier["straight_trucks"] == straight
    assert carrier["buses"] == buses
    trucks = carrier["equipment"]["straight_trucks"]
    assert trucks == {"owned": owned, "term_leased": term, "trip_leased": None}
    # The same shape for every kind of vehicle, with null where the company wrote nothing.
    assert all(set(kind) == set(BLANK) for kind in carrier["equipment"].values())
    assert "measures_not_given" not in carrier
    assert result.data["measures_not_given"] == []
    assert "owntruck" in seen[0] and "trptruck" in seen[0]
    # Only the fourth company proves that it owns at least 20 straight trucks.
    assert ((trucks["owned"] or 0) >= 20) is (row is OWNER)
    assert result.primitives[0].attributes == carrier


async def test_x3_every_kind_and_way_is_read_from_its_own_column(token) -> None:
    columns = [column for kind in FMCSA_EQUIPMENT.values() for column in kind.values()]
    assert len(columns) == len(set(columns)) == 39
    row = _row(9, "EXAMPLE MIXED FLEET", truck_units="500", power_units="780")
    row |= {column: str(place) for place, column in enumerate(columns, start=1)}
    (carrier,) = (await _call(token, _register([row]), {"state": "OH"})).data["carriers"]
    held = [count for kind in carrier["equipment"].values() for count in kind.values()]
    assert held == list(range(1, 40))
    assert carrier["equipment"]["truck_tractors"]["term_leased"] == int(row["trmtract"])
    assert carrier["equipment"]["school_buses_16_plus"]["owned"] == int(row["ownschool_16"])
    # The form names this column Bus, 16+. A passenger van holds 15 or fewer.
    assert carrier["equipment"]["buses_16_plus"]["owned"] == int(row["ownbus_16"])


async def test_x3_a_blank_is_unknown_and_the_note_says_so(token) -> None:
    result = await _call(token, _register(MATRIX), {"state": "OH"})
    notes = {c["usdot_number"]: c["counts_note"] for c in result.data["carriers"]}
    assert "does not mean zero" in notes["2"]
    assert "no count by kind of vehicle" in notes["3"]
    assert "null" in result.data["note"] and "not zero" in result.data["note"]
    assert "owned and leased" in result.data["note"]


@pytest.mark.parametrize("cell", ["", " ", "-3", "n/a", "²"])
async def test_x3_a_cell_that_is_no_number_is_unknown(token, cell) -> None:
    row = _row(6, "EXAMPLE ODD CELLS", power_units=cell, truck_units=cell, owntruck=cell)
    (carrier,) = (await _call(token, _register([row]), {"state": "OH"})).data["carriers"]
    assert (carrier["power_units"], carrier["total_trucks"]) == (None, None)
    assert (carrier["straight_trucks"], carrier["equipment"]["straight_trucks"]) == (None, BLANK)


async def test_x3_a_filed_zero_stays_zero(token) -> None:
    row = _row(6, "EXAMPLE SMALL", power_units="0", bus_units="0", owntruck=" 0 ")
    (carrier,) = (await _call(token, _register([row]), {"state": "OH"})).data["carriers"]
    assert (carrier["power_units"], carrier["buses"], carrier["straight_trucks"]) == (0, 0, 0)


@pytest.mark.parametrize(
    ("cells", "says"),
    [
        ({"truck_units": "99999", "owntruck": "99999"}, "99,999 owned straight trucks"),
        ({"truck_units": "5", "trmtrail": "99999"}, "99,999 term leased trailers"),
        ({"truck_units": "5", "owntruck": "4", "owntract": "7"}, "add up to 11"),
        ({"truck_units": "11", "owntruck": "4", "owntract": "7"}, None),
        ({"truck_units": "12", "owntruck": "4"}, None),
    ],
)
async def test_x3_typing_errors_by_kind_carry_the_warning(token, cells, says) -> None:
    row = _row(7, "EXAMPLE TYPO", power_units="12", total_drivers="12", **cells)
    (carrier,) = (await _call(token, _register([row]), {"state": "OH"})).data["carriers"]
    assert says in carrier["count_warning"] if says else carrier["count_warning"] is None


async def test_x3_dates_of_filing_loading_and_reading_stay_apart(token) -> None:
    result = await _call(token, _register([OWNER]), {"state": "OH"})
    assert result.data["carriers"][0]["counts_filed"] == "2026-08-09"
    assert result.data["table_loaded"] == "2026-12-25"
    assert result.provenance.fetched_at.date().isoformat() not in ("2026-08-09", "2026-12-25")


async def test_x3_inactive_and_pending_companies_say_so(token) -> None:
    rows = [
        _row(n, f"EXAMPLE {code or 'BLANK'}", status_code=code)
        for n, code in enumerate(("A", "I", "P", ""), start=1)
    ]
    del rows[3]["hm_ind"]
    found = (await _call(token, _register(rows), {"state": "OH", "active_only": False})).data[
        "carriers"
    ]
    assert [(c["usdot_status"], c["active"]) for c in found] == [
        ("active", True),
        ("inactive", False),
        ("pending", False),
        (None, None),
    ]
    assert [c["hazmat"] for c in found] == [False, False, False, None]


# ------------------------------------------------------------------ thresholds


FLEETS = [
    _row(owned, f"EXAMPLE OWNS {owned}", owntruck=str(owned), power_units="40", truck_units="40")
    for owned in (4, 14, 15, 19, 20, 21, 25, 26, 28)
] + [BUSES | {"dot_number": "101"}, UNSPECIFIED | {"dot_number": "103"}]
THRESHOLDS = [
    ({"min_owned_straight_trucks": 19, "max_owned_straight_trucks": 19}, [19]),
    ({"min_owned_straight_trucks": 20, "max_owned_straight_trucks": 20}, [20]),
    ({"min_owned_straight_trucks": 21}, [21, 25, 26, 28]),  # over 20
    ({"min_owned_straight_trucks": 20}, [20, 21, 25, 26, 28]),  # at least 20
    ({"min_owned_straight_trucks": 15, "max_owned_straight_trucks": 25}, [15, 19, 20, 21, 25]),
    ({"max_owned_straight_trucks": 19}, [4, 14, 15, 19]),
]


@pytest.mark.parametrize(("bounds", "wanted"), THRESHOLDS)
def test_x3_thresholds_count_owned_straight_trucks_only(bounds, wanted) -> None:
    search = CarrierSearch(state="OH", **bounds)
    found = [int(row["dot_number"]) for row in FLEETS if row_matches(row, search.filters())]
    assert found == wanted


@pytest.mark.parametrize(("bounds", "wanted"), THRESHOLDS)
async def test_x3_thresholds_in_a_local_copy(settings, tmp_path, bounds, wanted) -> None:
    pytest.importorskip("duckdb")
    local = settings.model_copy(update={"lakehouse_dir": _import(tmp_path, FLEETS)})
    result = await _call(local, _offline, {"state": "OH", **bounds})
    found = sorted(c["equipment"]["straight_trucks"]["owned"] for c in result.data["carriers"])
    assert found == wanted
    assert result.data["total"] == len(wanted)
    assert "left it blank" in result.data["note"]


async def test_x3_a_reader_of_records_alone_finds_who_owns_20_straight_trucks(token) -> None:
    """The mixed fleets, both sides of the threshold, a filed zero and a company without counts."""
    cells = {"power_units": "40", "truck_units": "40"}
    rows = MATRIX + [
        _row(19, "EXAMPLE NINETEEN", owntruck="19", **cells),
        _row(20, "EXAMPLE TWENTY", owntruck="20", **cells),
        _row(21, "EXAMPLE TWENTY ONE", owntruck="21", **cells),
        _row(30, "EXAMPLE ZERO", owntruck="0", trmtruck="40", **cells),
        _row(31, "EXAMPLE ABSENT"),
    ]
    call = RecordCall(
        provider="fmcsa-fleets", capability="carriers.search", options={"state": "OH", "limit": 20}
    )
    async with _gateway(token, _register(rows)) as gateway:
        full = await _ask(gateway, call.options)
        short = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call], limit=20), "test"
        )
    held = {
        one.identifiers["usdot_number"]: one.attributes["equipment"]["straight_trucks"]["owned"]
        for one in full.primitives
    }
    assert held == {
        "1": None, "2": 4, "3": None, "4": 28, "5": None,
        "19": 19, "20": 20, "21": 21, "30": 0, "31": None,
    }  # fmt: skip
    assert all(one.attributes["counts_filed"] == "2026-08-09" for one in full.primitives)
    # The short record leaves out a group without a value, and never turns it into a zero.
    shown = {
        one.identifiers["usdot_number"]: one.facts.get("equipment", {})
        .get("straight_trucks", {})
        .get("owned")
        for one in short.sources[0].records
    }
    assert shown == held


async def test_x3_a_threshold_reaches_the_register_and_says_whom_it_misses(token) -> None:
    seen: list[str] = []
    options = {"min_owned_straight_trucks": 20, "max_owned_straight_trucks": 30}
    result = await _call(token, _register([OWNER], seen), options)
    assert "`owntruck`::number >= 20 AND `owntruck`::number <= 30" in seen[0]
    assert "power_units`::number" not in seen[0]
    assert "left it blank" in result.data["note"]
    empty = await _call(token, _register([]), options)
    assert empty.data["carriers"] == [] and "left it blank" in empty.data["note"]


@pytest.mark.parametrize(
    ("bounds", "says"),
    [
        ({"max_owned_straight_trucks": 0}, "blank"),
        ({"min_owned_straight_trucks": 0}, "blank"),
        ({"min_owned_straight_trucks": 9, "max_owned_straight_trucks": 2}, "larger"),
        ({"min_owned_straight_trucks": 9, "monthly_table": True}, "only in FMCSA's full register"),
        ({"min_owned_straight_trucks": 9, "movers": True}, "only in FMCSA's full register"),
    ],
)
def test_x3_a_search_the_register_cannot_decide_is_refused(bounds, says) -> None:
    with pytest.raises(ValidationError, match=says):
        CarrierSearch(state="OH", **bounds)


async def test_x3_without_a_token_the_threshold_never_falls_back_to_power_units(settings) -> None:
    asked: list[str] = []

    def limited(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(429, headers={"retry-after": "0"}, json={})

    with pytest.raises(UpstreamRateLimited, match="min_owned_straight_trucks is only in") as caught:
        await _call(settings, limited, {"state": "OH", "min_owned_straight_trucks": 20})
    assert set(asked) == {"/resource/az4n-8mr2.json"}
    assert "PERGAMON_SOCRATA_APP_TOKEN" in caught.value.message


# ------------------------------------------------------------------ local copies


async def test_x3_a_local_copy_gives_the_same_facts_as_the_register(
    settings, token, tmp_path
) -> None:
    pytest.importorskip("duckdb")
    local = settings.model_copy(update={"lakehouse_dir": _import(tmp_path, MATRIX)})
    copied = await _call(local, _offline, {"state": "OH"})
    live = await _call(token, _register(MATRIX), {"state": "OH"})
    by_number = {c["usdot_number"]: c for c in live.data["carriers"]}
    assert {c["usdot_number"]: c for c in copied.data["carriers"]} == by_number
    assert copied.data["measures_not_given"] == []


async def test_x3_an_older_local_copy_still_works_and_asks_for_a_new_import(
    settings, tmp_path
) -> None:
    pytest.importorskip("duckdb")
    split = tuple(column for kind in FMCSA_EQUIPMENT.values() for column in kind.values())
    store = _import(tmp_path, MATRIX, without=split)
    local = settings.model_copy(update={"lakehouse_dir": store})
    result = await _call(local, _offline, {"state": "OH"})
    by_number = {c["usdot_number"]: c for c in result.data["carriers"]}
    owner = by_number["4"]
    assert (owner["power_units"], owner["total_trucks"]) == (28, 28)
    assert (owner["straight_trucks"], owner["equipment"]) == (None, None)
    assert owner["measures_not_given"] == ["straight_trucks", "equipment"]
    assert result.data["measures_not_given"] == ["straight_trucks", "equipment"]
    assert "lakehouse import fmcsa-fleets" in result.data["note"]
    with pytest.raises(InvalidOptions, match="lakehouse import fmcsa-fleets"):
        await _call(local, _offline, {"state": "OH", "min_owned_straight_trucks": 20})


# ------------------------------------------------------------------ sources with power units only


def _monthly(rows: list[dict[str, str]], sums: dict[str, str] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["$query"]
        if "distinct add_date" in query:
            return httpx.Response(200, json=[{"add_date": "27-NOV-26"}])
        if " as total" in query:
            return httpx.Response(200, json=[sums or {}])
        return httpx.Response(200, json=[] if "b7hi-urve" in request.url.path else rows)

    return handler


MONTHLY_ROW = {
    "dot_number": "900022",
    "legal_name": "EXAMPLE FREIGHT",
    "nbr_power_unit": "22",
    "driver_total": "20",
    "mcs150_date": "31-OCT-26",
}


@pytest.mark.parametrize("rows", [[MONTHLY_ROW], []])
async def test_x3_the_monthly_table_says_which_counts_it_lacks(settings, rows) -> None:
    result = await _call(settings, _monthly(rows), {"state": "OH", "min_trucks": 20})
    assert result.data["measures_not_given"] == NOT_GIVEN
    assert "cannot show how many are trucks or how many are owned" in result.data["note"]
    for carrier in result.data["carriers"]:
        assert carrier["power_units"] == 22
        assert carrier["measures_not_given"] == NOT_GIVEN
        # A missing measure is left out. It never arrives as a zero.
        assert not {"total_trucks", "straight_trucks", "buses", "equipment"} & carrier.keys()


async def test_x3_authority_lookup_keeps_the_limit_of_the_monthly_table(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = [MONTHLY_ROW] if "kjg3-diqy" in request.url.path else []
        return httpx.Response(200, json=rows)

    options = {"usdot_number": "900022"}
    result = await _call(settings, handler, options, capability="carriers.authority")
    assert result.data["carrier"]["power_units"] == 22
    assert result.data["carrier"]["measures_not_given"] == NOT_GIVEN


async def test_x3_a_sum_over_several_usdot_numbers_is_power_units_of_no_one_company(
    settings,
) -> None:
    sums = {"total": "3", "names": "2", "trucks": "70", "doubtful": "0", "old": "0"}
    sums |= {"phrase": "3", "phrase_trucks": "70"}
    options = {"name": "example freight", "include_total": True}
    data = (await _call(settings, _monthly([MONTHLY_ROW], sums), options)).data
    assert (data["trucks_total"], data["power_units_total"]) == (70, 70)
    assert (data["their_trucks"], data["their_power_units"]) == (70, 70)
    assert "70 power units together" in data["note"]
    assert "several USDOT numbers" in data["note"]


def _snapshot(units: str) -> str:
    cells = {"Legal Name": "EXAMPLE FREIGHT", "USDOT Number": "900022", "Power Units": units}
    rows = "".join(
        f'<TR><TH SCOPE="ROW"><A>{label}:</A></TH><TD><B>{value}&nbsp;</B></TD></TR>'
        for label, value in cells.items()
    )
    return f"<TITLE>SAFER Web - Company Snapshot</TITLE><TABLE>{rows}</TABLE>"


@pytest.mark.parametrize("units", ["22", ""])
async def test_x3_the_safer_page_says_which_counts_it_lacks(settings, units) -> None:
    result = await _call(
        settings,
        lambda request: httpx.Response(200, text=_snapshot(units)),
        {"query": "900022"},
        provider="fmcsa-safer",
        capability="carriers.get",
    )
    carrier = result.data["carrier"]
    assert carrier["power_units"] == units
    assert carrier["measures_not_given"] == NOT_GIVEN
    assert "how many are owned" in carrier["counts_note"]
    assert result.primitives[0].attributes["measures_not_given"] == NOT_GIVEN


# ------------------------------------------------------------------ operating authority


def _authority(status: str, **cells: str) -> dict[str, str]:
    return {
        "usdot_number": "900022",
        "legal_name": "EXAMPLE FREIGHT",
        "docket_number": "MC900022",
        "op_auth_type": "Motor Carrier of Property (Except Household Goods)",
        "op_auth_status": status,
        **cells,
    }


BROKER = {"op_auth_type": "Broker of Property (Except Household Goods)"}
FILING = {
    "usdot_number": "900022",
    "ins_form_code": "BMC-91X",
    "ins_type_code": "1",
    "effective_date": "20260908",
    "insurance_company_name": "Example Insurance Company",
}


@pytest.mark.parametrize(
    ("held", "filed", "active", "warns"),
    [
        ([_authority("Active")], [FILING], 1, False),
        ([_authority("Inactive")], [], 0, True),
        ([_authority("Inactive")], [FILING], 0, True),
        ([_authority("Pending")], [], 0, True),
        ([_authority("Active"), _authority("Inactive", **BROKER)], [FILING], 1, False),
        ([], [], 0, False),
    ],
    ids=["active", "inactive", "inactive with a filing", "pending", "mixed", "absent"],
)
async def test_an_authority_on_file_keeps_its_status_in_every_form(
    settings, held, filed, active, warns
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        tables = {"b7hi-urve": held, "6w58-hmdi": filed, "kjg3-diqy": [MONTHLY_ROW]}
        return httpx.Response(200, json=tables[Path(request.url.path).stem])

    call = RecordCall(
        provider="fmcsa-fleets",
        capability="carriers.authority",
        options={"usdot_number": "900022"},
    )
    async with _gateway(settings, handler) as gateway:
        full = await _ask(gateway, call.options, capability=call.capability)
        short = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call]), "test"
        )
    (source,) = short.sources
    (record,) = source.records
    wanted = [row["op_auth_status"] for row in held]
    for facts in (full.data["carrier"], full.primitives[0].attributes, record.facts):
        assert [one["status"] for one in facts["authorities"]] == wanted
        assert len(facts["insurance"]) == len(filed)
    for facts in (full.data, full.primitives[0].attributes, record.facts):
        assert (facts["authority_count"], facts["active_authority_count"]) == (len(held), active)
    # The name of the company is the whole title. It claims no authority.
    assert full.primitives[0].title == record.title == "EXAMPLE FREIGHT"
    assert ("None of the authorities on file is active" in full.data["note"]) is warns
    assert ("None of the authorities on file is active" in source.limitations) is warns
    assert ("no operating authority on file" in full.data["note"]) is (not held)


@pytest.mark.parametrize("statuses", [("Inactive", ""), ("", ""), ("Active", "")])
async def test_an_authority_without_a_status_is_not_called_inactive(settings, statuses) -> None:
    held = [_authority(status) for status in statuses]

    def handler(request: httpx.Request) -> httpx.Response:
        tables = {"b7hi-urve": held, "6w58-hmdi": [], "kjg3-diqy": [MONTHLY_ROW]}
        return httpx.Response(200, json=tables[Path(request.url.path).stem])

    options = {"usdot_number": "900022"}
    result = await _call(settings, handler, options, capability="carriers.authority")
    note = result.data["note"]
    assert "None of the authorities on file is active" not in note
    assert f"FMCSA gives no status for {statuses.count('')} of the authorities on file" in note


@pytest.mark.parametrize("unread", [" as total", "distinct add_date"])
@pytest.mark.parametrize("fails", ["slow", "another form"])
async def test_a_count_that_failed_behind_a_wrong_token_can_come_with_the_next_call(
    token, monkeypatch, unread, fails
) -> None:
    """The token stays wrong, but the monthly table can still give the missing count."""
    monkeypatch.setattr(sales_sources, "_MONTHLY_READ_SECONDS", 0.05)
    monkeypatch.setattr(sales_sources, "_LAST_ROW_SECONDS", 0.05)
    held = _monthly([MONTHLY_ROW], {"total": "1"})
    up = False

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == FULL:
            return httpx.Response(403, json={"message": "Invalid app_token specified"})
        if not up and unread in request.url.params["$query"]:
            if fails == "another form":
                return httpx.Response(200, json={"message": "maintenance"})
            await asyncio.sleep(0.3)
        return held(request)

    call = RecordCall(
        provider="fmcsa-fleets",
        capability="carriers.search",
        options={"state": "OH", "include_total": True},
    )
    async with _gateway(token, handler) as gateway:
        part = await _ask(gateway, call.options)
        assert part.partial and part.provenance.retry_helps
        assert part.provenance.check_settings == ["PERGAMON_SOCRATA_APP_TOKEN"]
        read = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call]), "test"
        )
        assert len(read.retry_calls) == 1
        up = True
        whole = await _ask(gateway, call.options)
        assert not whole.partial and whole.data["total"] == 1


# ------------------------------------------------------------------ what a caller sees first


async def test_x3_a_shortened_record_keeps_the_facts_it_is_told_to_keep(token, monkeypatch) -> None:
    result = await _call(token, _register([MOSTLY_LEASED]), {"state": "OH"})
    call = RecordCall(provider="fmcsa-fleets", capability="carriers.search", options={})
    kept = ("total_trucks", "straight_trucks", "equipment", "counts_note")
    monkeypatch.setitem(research._SOURCE_FACTS, "fmcsa-fleets", kept)
    record = _compact(call, result.primitives[0])
    assert record.facts["equipment"]["straight_trucks"] == BLANK | {"owned": 4, "term_leased": 26}
    assert (record.facts["straight_trucks"], record.facts["total_trucks"]) == (30, 30)
    assert not record.shortened


def test_x3_the_options_say_what_they_count() -> None:
    fields = CarrierSearch.model_json_schema()["properties"]
    for name in ("min_trucks", "max_trucks", "sort_by_trucks", "include_total"):
        assert "power units" in fields[name]["description"].casefold(), name
    assert "min_owned_straight_trucks" in fields["min_trucks"]["description"]
    assert "blank" in fields["min_owned_straight_trucks"]["description"]
    # Callers that send the old options still get the old search.
    assert "`power_units`::number >= 5" in CarrierSearch(min_trucks=5).build_soql_where()
    assert sales_sources._count_warning(99_999, 3).startswith("99,999 power units")


# ------------------------------------------------------------------ words that claim no more


async def test_x3_a_sum_says_which_counts_it_leaves_out(settings) -> None:
    sums = {"total": "3", "names": "3", "trucks": "70", "doubtful": "2", "old": "0"}
    sums |= {"phrase": "3", "phrase_trucks": "70"}
    options = {"name": "example freight", "include_total": True}
    note = (await _call(settings, _monthly([MONTHLY_ROW], sums), options)).data["note"]
    assert "every match" not in note
    assert "without the 2 counts that look like filing errors" in note
    assert "70 power units together, counted the same way" in note
    whole = sums | {"doubtful": "0"}
    note = (await _call(settings, _monthly([MONTHLY_ROW], whole), options)).data["note"]
    assert "power_units_total adds up all matches. " in note and "0 counts" not in note


async def test_x3_no_count_by_kind_can_be_a_tank_truck_fleet(token) -> None:
    """The form counts hazmat tank trucks apart and the public file has no column for them."""
    row = _row(8, "EXAMPLE TANK LINES", power_units="30", truck_units="30", hm_ind="Y")
    result = await _call(token, _register([row]), {"state": "OH"})
    note = result.data["carriers"][0]["counts_note"]
    assert "filed no count" not in note
    assert "public file holds no count by kind of vehicle" in note and "tank trucks" in note
    assert "tank trucks" in result.data["note"]


@pytest.mark.parametrize("row", [OWNER, UNSPECIFIED])
async def test_x3_what_the_total_of_trucks_holds_is_said_as_a_reading(token, row) -> None:
    result = await _call(token, _register([row]), {"state": "OH"})
    note = result.data["carriers"][0]["counts_note"]
    assert "total_trucks includes" not in note
    assert "total_trucks appears to include truck tractors. FMCSA does not say so" in note


async def test_x3_kinds_above_the_total_name_what_the_warning_rests_on(token) -> None:
    row = _row(7, "EXAMPLE TYPO", power_units="12", truck_units="5", owntruck="4", owntract="7")
    carrier = (await _call(token, _register([row]), {"state": "OH"})).data["carriers"][0]
    assert "appears to include both" in carrier["count_warning"]


# ------------------------------------------------------------------ a refused register


@pytest.mark.parametrize("setting", ["without a token", "with a token"])
async def test_x3_a_refused_owned_search_names_only_sources_that_count_them(
    settings, token, setting
) -> None:
    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "0"}, json={})

    chosen = token if setting == "with a token" else settings
    with pytest.raises(UpstreamRateLimited, match="is only in this register") as caught:
        await _call(chosen, limited, {"state": "OH", "min_owned_straight_trucks": 20})
    said = caught.value.details if isinstance(caught.value.details, dict) else {}
    assert "fmcsa-safer" not in caught.value.message
    assert "one_company" not in said
    # SAFER does show the cargo, so there the advice stays.
    with pytest.raises(UpstreamRateLimited, match="fmcsa-safer:carriers.get"):
        await _call(chosen, limited, {"state": "OH", "cargo": "garbage"})


async def test_x3_a_slow_owned_search_does_not_send_the_caller_to_power_units(token) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(UpstreamError, match="did not answer within") as caught:
        await _call(token, slow, {"state": "OH", "min_owned_straight_trucks": 20})
    assert "fmcsa-safer" not in caught.value.message


def _refused_then_monthly(rows: list[dict[str, str]], status: int, seen: list[str]):
    monthly = _monthly(rows)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == FULL:
            wait = "30" if status == 403 else "0"
            return httpx.Response(status, headers={"retry-after": wait}, json={})
        return monthly(request)

    return handler


@pytest.mark.parametrize("status", [429, 403])
@pytest.mark.parametrize("rows", [[MONTHLY_ROW], []], ids=["rows", "none"])
async def test_x5_the_monthly_table_after_a_refusal_is_a_whole_answer(token, rows, status) -> None:
    """The same table gives the same rows to a caller without a token, and that answer is kept."""
    seen: list[str] = []
    async with _gateway(token, _refused_then_monthly(rows, status, seen)) as gateway:
        first = await _ask(gateway, {"state": "OH"})
        asked = len(seen)
        again = await _ask(gateway, {"state": "OH"})
        call = RecordCall(
            provider="fmcsa-fleets", capability="carriers.search", options={"state": "OH"}
        )
        read = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call]), "test"
        )
    assert "refused this search" in first.data["note"]
    assert (first.provenance.failed_reads, first.partial) == (0, False)
    assert again.provenance.cache_hit and len(seen) == asked
    assert read.status == ("complete" if rows else "empty")


# A 403 that names a wait is a limit, and no word about the token.
@pytest.mark.parametrize("status", [429, 403])
async def test_x5_dates_the_monthly_table_lacks_are_no_clean_empty_after_a_refusal(
    token, status
) -> None:
    since = datetime.now(UTC).date().isoformat()
    options = {"state": "OH", "registered_since": since}
    result = await _call(token, _refused_then_monthly([], status, []), options)
    assert result.partial and "An empty answer is not a no" in result.data["note"]
    assert result.provenance.retry_helps  # The full register can answer the same call later.
    assert result.provenance.check_settings is None
    assert "wrong app token" not in result.data["note"]


@pytest.mark.parametrize("status", [401, 403])
async def test_x5_the_newest_weeks_behind_a_wrong_token_need_the_right_one(token, status) -> None:
    setting = "PERGAMON_SOCRATA_APP_TOKEN"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == FULL:
            return httpx.Response(status, json={"message": "Invalid app_token specified"})
        return _monthly([])(request)

    since = datetime.now(UTC).date().isoformat()
    call = RecordCall(
        provider="fmcsa-fleets",
        capability="carriers.search",
        options={"state": "OH", "registered_since": since},
    )
    async with _gateway(token, handler) as gateway:
        full = await _ask(gateway, call.options)
        read = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call]), "test"
        )
        whole = await _ask(gateway, {"state": "OH"})
    assert full.partial and not full.provenance.retry_helps
    assert full.provenance.check_settings == [setting] and setting in full.data["note"]
    assert read.status == "failed" and not read.retry_calls
    # Without such dates the monthly table answers whole, and still names the wrong token.
    assert not whole.partial and whole.provenance.check_settings == [setting]


async def test_x5_dates_the_monthly_table_lacks_need_the_token(settings) -> None:
    since = datetime.now(UTC).date().isoformat()
    monthly = _monthly([], {"total": "0"})
    result = await _call(settings, monthly, {"state": "OH", "registered_since": since})
    assert result.partial and "An empty answer is not a no" in result.data["note"]
    assert not (await _call(settings, monthly, {"state": "OH"})).partial
    # Nobody is told to repeat a call that can never bring them.
    call = RecordCall(
        provider="fmcsa-fleets",
        capability="carriers.search",
        options={"state": "OH", "registered_since": since},
    )
    async with _gateway(settings, monthly) as gateway:
        read = await Research(gateway._registry, gateway, 5).read(
            RecordsRequest(calls=[call]), "test"
        )
    assert read.status == "failed" and read.sources[0].incomplete and not read.retry_calls
    assert "Try the same call again" not in (read.sources[0].limitations or "")


# ------------------------------------------------------------------ one failed part


@pytest.mark.parametrize("more", [{}, {"include_total": True}, {"sort_by_trucks": True}])
async def test_x6_pages_of_the_full_register_never_overlap(token, more) -> None:
    """A portal promises no order that the query does not name."""
    rows = [_row(n, f"EXAMPLE {n} HAULING", power_units="5") for n in range(1, 8)]
    asked = 0

    def shuffled(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        query = json.loads(request.content)["query"]
        if "count(*)" in query:
            return httpx.Response(200, json=[{"total": str(len(rows))}])
        asked += 1
        listed = rows if re.search(r"ORDER BY .*dot_number", query) else rows[::-1] * (asked % 2)
        listed = listed or rows
        start = int(found[1]) if (found := re.search(r"OFFSET (\d+)", query)) else 0
        size = int(re.search(r"LIMIT (\d+)", query)[1])  # type: ignore[index]
        return httpx.Response(200, json=listed[start : start + size])

    seen: list[str] = []
    async with _gateway(token, shuffled) as gateway:
        for offset in range(0, len(rows), 2):
            page = await _ask(gateway, {"state": "OH", "limit": 2, "offset": offset, **more})
            seen += [one["usdot_number"] for one in page.data["carriers"]]
    assert sorted(seen) == sorted(row["dot_number"] for row in rows)


@pytest.mark.parametrize("status", [429, 503])
async def test_x5_good_rows_outlive_a_failed_total(settings, token, status) -> None:
    down = True

    def monthly(request: httpx.Request) -> httpx.Response:
        if down and " as total" in request.url.params["$query"]:
            return httpx.Response(status, headers={"retry-after": "0"}, json={})
        return _monthly([MONTHLY_ROW], {"total": "1"})(request)

    def full(request: httpx.Request) -> httpx.Response:
        if "count(*)" not in json.loads(request.content)["query"]:
            return httpx.Response(200, json=[OWNER])
        if down:
            return httpx.Response(status, headers={"retry-after": "0"}, json={})
        return httpx.Response(200, json=[{"total": "1"}])

    options = {"state": "OH", "include_total": True}
    for chosen, handler, table in (
        (settings, monthly, "monthly"),
        (token, full, "full register"),
    ):
        down = True
        async with _gateway(chosen, handler) as gateway:
            result = await _ask(gateway, options)
            assert (result.data["table"], result.data["count"]) == (table, 1)
            assert result.data["total"] is None and result.partial
            assert "total could not be read" in result.data["note"]
            down = False
            again = await _ask(gateway, options)
            assert (again.data["total"], again.partial) == (1, False)
            assert not again.provenance.cache_hit


async def test_x7_a_missing_data_date_is_read_again(settings, monkeypatch) -> None:
    down = True

    def handler(request: httpx.Request) -> httpx.Response:
        if down and "distinct add_date" in request.url.params["$query"]:
            return httpx.Response(200, json={"message": "busy"})
        return _monthly([MONTHLY_ROW])(request)

    async with _gateway(settings, handler) as gateway:
        first = await _ask(gateway, {"state": "OH"})
        assert first.data["data_date"] is None and first.data["count"] == 1
        assert first.provenance.failed_reads
        down = False
        second = await _ask(gateway, {"state": "OH"})
        assert second.data["data_date"] == "2026-11-27"
        assert second.provenance.failed_reads == 0
        # The date is then held for the day, and an answer that uses it says so.
        third = await _ask(gateway, {"state": "TX"})
        assert second.provenance.oldest_read_at is None
        assert third.provenance.oldest_read_at is not None


async def test_x7_a_search_collected_later_keeps_the_time_of_its_read(token) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json=[OWNER])

    waiting = token.model_copy(update={"slow_search_wait_seconds": 0.01})
    async with _gateway(waiting, slow) as gateway:
        with pytest.raises(UpstreamError, match="in the background"):
            await _ask(gateway, {"state": "OH"})
        await asyncio.sleep(0.1)
        done = datetime.now(UTC)
        await asyncio.sleep(0.02)
        result = await _ask(gateway, {"state": "OH"})
    assert result.provenance.fetched_at <= done


# ------------------------------------------------------------------ local files


LOCAL = {
    "form5500.parquet": (
        "dol-form5500",
        "plans.search",
        {"query": "example"},
        "SELECT '1' AS ack_id, 'EXAMPLE FREIGHT' AS sponsor_name, '000000001' AS ein, "
        "'EXAMPLE PLAN' AS plan_name, '2025' AS plan_year, 'DAYTON' AS city, 'OH' AS state, "
        "'45402' AS zip, 12 AS active_participants, 14 AS total_participants",
    ),
    "osha_ita.parquet": (
        "osha-ita",
        "establishments.search",
        {"query": "example"},
        "SELECT '1' AS establishment_id, 'EXAMPLE FREIGHT' AS company_name, "
        "'DAYTON YARD' AS establishment_name, '1 MAIN ST' AS street_address, 'DAYTON' AS city, "
        "'OH' AS state, '45402' AS zip_code, '484110' AS naics_code, "
        "12 AS annual_average_employees, 24000 AS total_hours_worked, '2025' AS year_filing_for",
    ),
    "foursquare/places.parquet": (
        "foursquare-places",
        "places.search",
        {"min_lon": -85, "max_lon": -84, "min_lat": 39, "max_lat": 40},
        "SELECT '1' AS fsq_place_id, 'Example Freight' AS name, 39.7 AS latitude, "
        "-84.2 AS longitude, '1 Main St' AS address, 'Dayton' AS locality, 'OH' AS region, "
        "'45402' AS postcode, 'US' AS country, NULL AS tel, NULL AS website, "
        "['Freight'] AS fsq_category_labels",
    ),
}


@pytest.mark.parametrize("file", ["fmcsa_fleets.parquet", *LOCAL])
async def test_x7_a_local_file_says_when_it_was_imported(settings, tmp_path, file) -> None:
    """The file was written long before this call, so the call reads nothing new."""
    duckdb = pytest.importorskip("duckdb")
    store = tmp_path / "store"
    if file == "fmcsa_fleets.parquet":
        store = _import(tmp_path, [OWNER])
        provider, capability, options = "fmcsa-fleets", "carriers.search", {"state": "OH"}
    else:
        provider, capability, options, rows = LOCAL[file]
        (store / file).parent.mkdir(parents=True)
        duckdb.sql(rows).write_parquet(str(store / file))
    imported = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
    os.utime(store / file, (imported.timestamp(), imported.timestamp()))
    local = settings.model_copy(update={"lakehouse_dir": store})
    result = await _call(local, _offline, options, provider=provider, capability=capability)
    assert result.data["count"] == 1
    assert result.provenance.fetched_at == result.provenance.oldest_read_at == imported
    assert result.data["local_copy_imported"] == "2026-03-02"
    assert "2026-03-02" in result.data["note"] and "can be older" in result.data["note"]


# ------------------------------------------------------------------ the table finder


def _catalog(host: str, title: str) -> httpx.Response:
    resource = {"id": "aaaa-0001", "name": title, "columns_field_name": ["contact"]}
    table = {"metadata": {"domain": host}, "resource": resource}
    return httpx.Response(200, json={"results": [table], "resultSetSize": 1})


@pytest.mark.parametrize("status", [403, 503])
@pytest.mark.parametrize("query", ["building permits Chicago", "bee hives Chicago"])
async def test_x6_tables_of_one_place_are_no_answer_for_all_places(settings, query, status) -> None:
    """With the shared catalog shut only the named portal is searched. That is a narrower answer."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.us.socrata.com":
            return httpx.Response(status, headers={"retry-after": "0"}, json={})
        if "bee" in request.url.params["q"]:
            return httpx.Response(200, json={"results": [], "resultSetSize": 0})
        return _catalog(request.url.host, "Building Permits")

    result = await _call(
        settings,
        handler,
        {"query": query},
        provider="open-data-finder",
        capability="datasets.find",
    )
    assert result.partial and "Other places were not searched" in result.data["note"]


@pytest.mark.parametrize("status", [404, 503])
async def test_x5_the_finder_says_when_the_own_tables_of_a_place_were_not_read(
    settings, status
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("domains"):
            return httpx.Response(status, headers={"retry-after": "0"}, json={})
        return _catalog("www.dallasopendata.com", "Demolition List")

    result = await _call(
        settings,
        handler,
        {"query": "demolition permits in Chicago"},
        provider="open-data-finder",
        capability="datasets.find",
    )
    assert [table["title"] for table in result.data["datasets"]] == ["Demolition List"]
    assert result.partial and result.data["note"].startswith("The own tables of Chicago")
    assert "could not be read" in result.data["note"]
