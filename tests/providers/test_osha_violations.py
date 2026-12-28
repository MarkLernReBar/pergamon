"""OSHA inspections. Column names follow the published files and every row is made up."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import zipfile

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
)
from pergamon.http import HttpGateway
from pergamon.providers import osha_files
from pergamon.providers import osha_violations as osha

KEY = "made-up-key"
SEARCH, GET = "inspections.search", "inspections.get"
INSPECTION = (
    "ACTIVITY_NR REPORTING_ID ESTAB_NAME SITE_ADDRESS SITE_CITY SITE_STATE SITE_ZIP OWNER_TYPE "
    "SAFETY_HLTH NAICS_CODE INSP_TYPE INSP_SCOPE NR_IN_ESTAB OPEN_DATE CLOSE_CASE_DATE LOAD_DT"
).split()
VIOLATION = (
    "ACTIVITY_NR CITATION_ID DELETE_FLAG STANDARD VIOL_TYPE ISSUANCE_DATE ABATE_DATE "
    "CURRENT_PENALTY INITIAL_PENALTY CONTEST_DATE FINAL_ORDER_DATE NR_INSTANCES NR_EXPOSED"
).split()


def stamp(day: str | None) -> str:
    return f"{day} 00:00:00+00:00" if day else "NaT"


def visit(number: int, name: str, opened: str, closed: str | None = None, **more: str) -> dict:
    return {
        "ACTIVITY_NR": number, "REPORTING_ID": "0", "ESTAB_NAME": name,
        "SITE_ADDRESS": "1 MAIN ST, UNIT 2", "SITE_CITY": "DAYTON", "SITE_STATE": "OH",
        "SITE_ZIP": "45402", "OWNER_TYPE": "A", "SAFETY_HLTH": "S", "NAICS_CODE": "238160",
        "INSP_TYPE": "H", "INSP_SCOPE": "B", "NR_IN_ESTAB": "12", "OPEN_DATE": stamp(opened),
        "CLOSE_CASE_DATE": stamp(closed), "LOAD_DT": stamp("2026-12-26"), **more,
    }  # fmt: skip


def cited(number: int, citation: str, fine: str, kind: str = "S", **more: str) -> dict:
    return {
        "ACTIVITY_NR": number, "CITATION_ID": citation, "DELETE_FLAG": "",
        "STANDARD": "19260501 B13", "VIOL_TYPE": kind, "ISSUANCE_DATE": stamp("2026-04-01"),
        "ABATE_DATE": "NaT", "CURRENT_PENALTY": fine, "INITIAL_PENALTY": "9000.00",
        "CONTEST_DATE": "NaT", "FINAL_ORDER_DATE": "NaT", "NR_INSTANCES": "1",
        "NR_EXPOSED": "3.0", **more,
    }  # fmt: skip


VISITS = [
    [
        visit(900000009, "OLD MILL INC", "2014-05-01"),
        visit(700000005, "ACME ROOFING LLC", "2017-05-01", "2018-01-02"),
        visit(700000004, "ACME ROOFING OF TEXAS", "2025-02-14", SITE_STATE="TX"),
    ],
    [
        visit(700000001, 'ACME, "ROOFING" LLC', "2026-03-02", NR_IN_ESTAB="nan"),
        visit(700000002, "Café Straße Bistro", "2024-07-29", INSP_TYPE="N", NAICS_CODE="000000"),
        visit(700000003, "QUIET SHOP", "2026-11-30", SITE_CITY="Akron"),
    ],
]
CITED = [
    [
        cited(700000005, "01001", "750.00", ISSUANCE_DATE=stamp("2017-07-01")),
        cited(900000009, "01001", "50.00", ISSUANCE_DATE=stamp("2014-07-01")),
    ],
    [
        # A wrong date of issue does not lose the violation.
        cited(700000001, "01002", "nan", "O", ISSUANCE_DATE=stamp("1996-04-01")),
        cited(700000001, "01001", "4500.50"),
        cited(700000001, "01003", "100.00", DELETE_FLAG="X"),
        cited(700000004, "01001", "17630.00", "W"),
        cited(700000002, "01001", "80.00", DELETE_FLAG="X"),
    ],
]


def archive(parts: list[list[dict]], columns: list[str], **how: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", **how) as zipped:
        for number, rows in enumerate(parts, 1):
            text = io.StringIO()
            table = csv.DictWriter(text, columns, lineterminator="\n")
            table.writeheader()
            table.writerows(rows)
            zipped.writestr(f"2026-12-26_chunk_{number}.csv", "\ufeff" + text.getvalue())
    return buffer.getvalue()


def files(visits=VISITS, violations=CITED) -> dict[str, bytes]:
    return {
        osha.INSPECTIONS_URL: archive(visits, INSPECTION),
        osha.VIOLATIONS_URL: archive(violations, VIOLATION),
    }


def ranged(request: httpx.Request, blobs: dict[str, bytes], etag: str = "one") -> httpx.Response:
    blob = blobs[str(request.url)]
    first, _, last = request.headers["range"].removeprefix("bytes=").partition("-")
    start = int(first) if first else max(0, len(blob) - int(last))
    end = min(int(last), len(blob) - 1) if first else len(blob) - 1
    return httpx.Response(
        206,
        content=blob[start : end + 1],
        headers={"Content-Range": f"bytes {start}-{end}/{len(blob)}", "ETag": etag},
    )


def adapter_for(settings, handler, *, keyed: bool = False) -> osha.OshaViolationsAdapter:
    if keyed:
        settings = settings.model_copy(update={"dol_api_key": KEY})
    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return osha.OshaViolationsAdapter(settings, gateway)


def by_files(settings, blobs=None, seen: list | None = None) -> osha.OshaViolationsAdapter:
    given = files() if blobs is None else blobs

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path.split("/")[-1], request.headers["range"]))
        return ranged(request, given)

    return adapter_for(settings, handler)


def numbers(result) -> list[str]:
    return [row["activity_nr"] for row in result.data["inspections"]]


async def test_search_adds_up_the_fines_and_leaves_deleted_violations_out(settings) -> None:
    adapter = by_files(settings)
    result = await call_adapter(adapter, SEARCH, {"company_name": "Roofing Acme, Inc."})
    assert numbers(result) == ["700000004", "700000001"]  # The highest fine comes first.
    row = result.data["inspections"][1]
    assert row["establishment_name"] == 'ACME, "ROOFING" LLC'
    assert (row["street"], row["employees_at_site"]) == ("1 MAIN ST, UNIT 2", None)
    assert (row["violation_count"], row["total_current_penalty"]) == (2, 4500.5)
    assert row["total_initial_penalty"] == 18_000
    assert row["violations_by_type"] == {"other_than_serious": 1, "serious": 1}
    assert (row["inspection_type"], row["reason"]) == ("Planned", "planned")
    assert (row["open_date"], row["case_status"]) == ("2026-03-02", "open")
    assert result.data["covers"]["opened_from"] == "2021-01-01"
    assert result.data["covers"]["inspections_by_year"] == {"2024": 1, "2025": 1, "2026": 2}
    assert result.primitives[1].kind == "event"

    newest = await call_adapter(adapter, SEARCH, {"company_name": "acme", "sort": "newest"})
    assert numbers(newest) == ["700000001", "700000004"]
    first = await call_adapter(adapter, SEARCH, {"naics": "238", "limit": 1})
    assert (first.data["total_matches"], first.page.next_cursor) == (3, "1")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "Texas", "violations_only": True, "min_penalty": 10_000}, ["700000004"]),
        ({"state": "OH", "min_penalty": 10_000}, []),
        ({"city": "akron"}, ["700000003"]),
        ({"zip_code": "45402", "reason": "emphasis_program"}, ["700000002"]),
        ({"company_name": "STRASSE"}, ["700000002"]),
        ({"state": "OH", "opened_from": "2024-01-01", "opened_to": "2024-12-31"}, ["700000002"]),
    ],
)
async def test_filters(settings, options, expected) -> None:
    assert numbers(await call_adapter(by_files(settings), SEARCH, options)) == expected


async def test_no_violation_row_is_unknown_and_not_clean(settings) -> None:
    adapter = by_files(settings)
    result = await call_adapter(adapter, SEARCH, {"company_name": "quiet"})
    row = result.data["inspections"][0]
    assert row["violations_known"] is False
    assert (row["violation_count"], row["total_current_penalty"]) == (None, None)
    assert "never means a clean record" in result.data["not_a_clean_record"]
    assert "not known" in result.primitives[0].summary
    one = await call_adapter(adapter, GET, {"activity_nr": "700000003"})
    assert one.data["inspection"]["violations_known"] is False
    # OSHA deleted the only violation of this one, so its result is known.
    deleted = await call_adapter(adapter, GET, {"activity_nr": "700000002.015"})
    assert deleted.data["inspection"]["violations_known"] is True
    assert deleted.data["inspection"]["violation_count"] == 0


async def test_an_earlier_date_reads_further_back_and_names_what_is_missing(settings) -> None:
    adapter = by_files(settings)
    await call_adapter(adapter, SEARCH, {"state": "OH"})
    result = await call_adapter(
        adapter, SEARCH, {"company_name": "acme roof", "state": "OH", "opened_from": "2010-01-01"}
    )
    assert numbers(result) == ["700000001", "700000005"]
    assert result.data["inspections"][1]["total_current_penalty"] == 750
    assert result.data["covers"]["opened_from"] == "2016-01-01"
    assert "PERGAMON_DOL_API_KEY" in result.data["note"]
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_DOL_API_KEY"):
        await call_adapter(adapter, SEARCH, {"state": "OH", "opened_to": "2015-01-01"})
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_DOL_API_KEY"):
        await call_adapter(adapter, GET, {"activity_nr": "900000009"})


@pytest.mark.parametrize("piece", [90, 211, 5_000])
async def test_pieces_and_stretches_neither_lose_nor_double_a_row(
    settings, monkeypatch, piece: int
) -> None:
    visits = [
        [visit(n, f"SITE {n}", f"20{16 + n % 11}-05-0{1 + n % 9}") for n in range(a, a + 40)]
        for a in (1000, 2000, 3000)
    ]
    violations = [
        [cited(row["ACTIVITY_NR"], f"0{k}", str(k)) for row in part for k in (1, 2)]
        for part in visits
    ]
    blobs = files(visits, violations)
    size = len(blobs[osha.VIOLATIONS_URL])
    monkeypatch.setattr(osha_files, "_PIECE_BYTES", piece)
    monkeypatch.setattr(osha_files, "_VIOLATION_BYTES", {osha.RECENT: size // 2, osha.OLDER: size})
    held = osha_files.OshaFiles(
        settings,
        HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda r: ranged(r, blobs)),
            resolve_dns=False,
        ),
        "osha-violations",
    )
    half = (await held.since(osha.RECENT)).table._db.execute("SELECT count(*) FROM violation")
    assert 100 < half.fetchone()[0] < 140
    table = (await held.since(osha.OLDER)).table
    rows = table._db.execute("SELECT activity_nr, citation_id FROM violation").fetchall()
    assert sorted(map(tuple, rows)) == sorted(
        (row["ACTIVITY_NR"], row["CITATION_ID"]) for part in violations for row in part
    )
    assert table._db.execute("SELECT count(*) FROM inspection").fetchone()[0] == 120


async def test_a_new_file_between_two_reads_starts_over(settings) -> None:
    blobs, version = files(), ["one"]
    adapter = adapter_for(settings, lambda r: ranged(r, blobs, version[0]))
    await call_adapter(adapter, SEARCH, {"state": "OH"})
    version[0] = "two"
    result = await call_adapter(adapter, SEARCH, {"state": "OH", "opened_from": "2016-01-01"})
    assert result.data["total_matches"] == 4


async def test_a_file_replaced_during_the_read_is_an_error(settings) -> None:
    blobs, calls = files(), iter(range(100))
    adapter = adapter_for(settings, lambda r: ranged(r, blobs, str(next(calls))))
    with pytest.raises(UpstreamError, match="replaced"):
        await call_adapter(adapter, SEARCH, {"state": "OH"})


async def test_one_read_serves_callers_that_come_together_or_give_up(settings) -> None:
    seen: list = []
    started, release = asyncio.Event(), asyncio.Event()
    blobs = files()

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["range"])
        started.set()
        await release.wait()
        return ranged(request, blobs)

    adapter = adapter_for(settings, handler)
    first = asyncio.create_task(call_adapter(adapter, SEARCH, {"state": "OH"}))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    await asyncio.gather(
        call_adapter(adapter, SEARCH, {"state": "OH"}),
        call_adapter(adapter, SEARCH, {"state": "TX"}),
    )
    assert seen.count("bytes=-65536") == 2


async def test_a_year_with_too_few_rows_is_named(settings, monkeypatch) -> None:
    result = await call_adapter(by_files(settings), SEARCH, {"state": "OH"})
    assert "incomplete for 2024, 2025" in result.data["note"]
    monkeypatch.setattr(osha_files, "_FEWEST_A_YEAR", 1)
    result = await call_adapter(by_files(settings), SEARCH, {"state": "OH"})
    assert "incomplete" not in result.data["note"]


def other_columns() -> dict[str, bytes]:
    return files() | {osha.VIOLATIONS_URL: archive([[{"ID": 1}]], ["ID"])}


def packed() -> dict[str, bytes]:
    small = archive(VISITS, INSPECTION, compression=zipfile.ZIP_DEFLATED)
    return files() | {osha.INSPECTIONS_URL: small}


@pytest.mark.parametrize(
    ("blobs", "message"),
    [
        (other_columns(), "changed the columns"),
        (packed(), "packs"),
        (files(violations=[[cited(700000001, "1", "lots")]]), "not a number"),
        (files(visits=[[visit(1, "", "2026-01-01")]]), "no name"),
        (files(visits=[[visit(1, "OLD", "2012-01-01")]]), "no recent"),
        ({osha.INSPECTIONS_URL: b"x" * 99, osha.VIOLATIONS_URL: b"x"}, "not a readable zip"),
    ],
)
async def test_a_foreign_file_is_an_error(settings, blobs, message) -> None:
    with pytest.raises(UpstreamError, match=message):
        await call_adapter(by_files(settings, blobs), SEARCH, {"state": "OH"})


async def test_a_web_page_in_place_of_the_file_is_an_error(settings) -> None:
    adapter = adapter_for(settings, lambda r: httpx.Response(200, html="<h1>Blocked</h1>"))
    with pytest.raises(UpstreamError, match="no longer sends parts"):
        await call_adapter(adapter, SEARCH, {"company_name": "Acme"})


# The API, for the years before 2016

VISIT = {
    "activity_nr": 300000001, "estab_name": "ACME ROOFING LLC", "site_address": "1 MAIN ST",
    "site_city": "DAYTON", "site_state": "OH", "site_zip": "45402", "owner_type": "A",
    "safety_hlth": "S", "naics_code": "238160", "insp_type": "H", "insp_scope": "B",
    "nr_in_estab": "12", "open_date": "2013-03-02T00:00:00", "close_case_date": None,
}  # fmt: skip


def told(citation: str, kind: str, fine: str | None, **more) -> dict:
    return {
        "activity_nr": 300000001, "citation_id": citation, "delete_flag": None,
        "standard": "19260501 B13", "viol_type": kind, "issuance_date": "2013-04-01T00:00:00",
        "abate_date": None, "current_penalty": fine, "initial_penalty": "9000.00",
        "contest_date": None, "final_order_date": None, "nr_instances": 1, "nr_exposed": 3, **more,
    }  # fmt: skip


TOLD = [
    told("01002", "O", None),
    told("01001", "S", "4500.50"),
    told("01003", "S", "100.00", delete_flag="X"),
]


def step(citation: str, event: str, day: str, fine: str | None, **more) -> dict:
    return {
        "activity_nr": 300000001, "citation_id": citation, "pen_fta": "P", "hist_event": event,
        "hist_date": f"{day}T00:00:00", "hist_penalty": fine, "hist_abate_date": None,
        "hist_vtype": "S", **more,
    }  # fmt: skip


def by_api(settings, *, visits=None, violations=None, history=(), status=200, seen=None):
    blobs = files()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "apiprod.dol.gov":
            assert "X-API-KEY" not in request.url.params
            return ranged(request, blobs)
        assert request.url.params["X-API-KEY"] == KEY
        if seen is not None:
            seen.append((request.url.path, dict(request.url.params)))
        if status != 200:
            return httpx.Response(status)
        given, usual = {
            "inspection": (visits, [VISIT]),
            "violation": (violations, TOLD),
            "violation_event": (history, []),
        }[request.url.path.split("/")[-2]]
        rows = usual if given is None else given
        return httpx.Response(200, json={"data": list(rows)}) if rows else httpx.Response(204)

    return adapter_for(settings, handler, keyed=True)


OLD = {"state": "OH", "opened_to": "2015-12-31"}


async def test_only_older_inspections_come_from_the_api(settings) -> None:
    seen: list = []
    result = await call_adapter(
        by_api(settings, seen=seen),
        SEARCH,
        {
            "company_name": "Acme Roofing",
            "state": "oh",
            "naics": "238",
            "opened_from": "2013-01-01",
            "opened_to": "2013-12-31",
            "limit": 1,
        },
    )
    row = result.data["inspections"][0]
    assert (row["violation_count"], row["total_current_penalty"]) == (2, 4500.5)
    assert row["total_initial_penalty"] == 18_000
    assert (row["reason"], row["scope"], row["open_date"]) == ("planned", "partial", "2013-03-02")
    assert result.data["more_may_follow"] is True
    assert result.page.next_cursor == "1"
    where = json.loads(seen[0][1]["filter_object"])["and"]
    assert {"field": "naics_code", "operator": "like", "value": "238%"} in where
    assert {"field": "open_date", "operator": "gt", "value": "2012-12-31"} in where
    assert {"field": "open_date", "operator": "lt", "value": "2014-01-01"} in where
    assert [f["value"] for f in where[:2]] == ["%ACME%", "%ROOFING%"]
    assert json.loads(seen[1][1]["filter_object"])["value"] == ["300000001"]


async def test_a_search_over_both_keeps_them_apart(settings) -> None:
    seen: list = []
    asked = {"company_name": "acme roofing", "state": "OH", "opened_from": "2010-01-01"}
    result = await call_adapter(by_api(settings, seen=seen), SEARCH, asked)
    assert numbers(result) == ["700000001", "700000005"]
    assert [r["activity_nr"] for r in result.data["older_inspections"]] == ["300000001"]
    assert len(result.primitives) == 3
    where = json.loads(seen[0][1]["filter_object"])["and"]
    assert {"field": "open_date", "operator": "lt", "value": "2016-01-01"} in where
    # The files still answer when the API does not.
    refused = await call_adapter(by_api(settings, status=401), SEARCH, asked)
    assert len(refused.data["inspections"]) == 2
    assert "refused the key" in refused.data["note"]


async def test_recent_searches_leave_the_api_alone(settings) -> None:
    seen: list = []
    await call_adapter(by_api(settings, seen=seen), SEARCH, {"state": "OH"})
    assert seen == []


async def test_an_older_visit_without_violation_rows_is_unknown(settings) -> None:
    adapter = by_api(settings, violations=[])
    row = (await call_adapter(adapter, SEARCH, OLD)).data["inspections"][0]
    assert row["violations_known"] is False
    assert (row["violation_count"], row["total_current_penalty"]) == (None, None)
    kept = await call_adapter(adapter, SEARCH, OLD | {"violations_only": True})
    assert kept.data["inspections"] == []


async def test_the_history_fills_in_what_the_violation_table_lacks(settings) -> None:
    history = [
        step("01001", "I", "2013-06-01", "2000"),
        step("01001", "Z", "2013-04-01", "5000"),
        step("01001", "C", "2013-07-01", "5000"),
        step("01001", "Q", "2013-09-01", "5000", hist_vtype=None),
        step("01002", "Z", "2013-04-01", "700"),
        step("01002", "C", "2013-04-20", "700"),
        step("01002", "Z", "2013-07-01", "90", pen_fta="F"),
        step("01003", "Z", "2013-04-01", "4200"),
        step("01003", "I", "2013-06-01", None),
    ]
    result = await call_adapter(
        by_api(settings, violations=[], history=history), GET, {"activity_nr": "300000001"}
    )
    first, second, third = result.data["violations"]
    assert (first["type"], first["issued"]) == ("serious", "2013-04-01")
    # The contest came last and repeats the first fine.
    assert (first["first_fine_usd"], first["fine_usd"]) == (5000, 2000)
    assert (first["last_event"], first["last_event_on"]) == ("national_office_change", "2013-09-01")
    assert (second["fine_usd"], second["contested"]) == (700, "2013-04-20")
    assert (third["fine_usd"], third["maybe_withdrawn"]) == (0, True)
    assert result.data["inspection"]["total_current_penalty"] == 2700


async def test_the_api_adds_the_last_step_to_a_case_from_the_files(settings) -> None:
    history = [
        step("01001", "I", "2026-06-01", "1", activity_nr=700000001),
        step("01009", "Z", "2026-06-01", "1", activity_nr=700000001),
    ]
    result = await call_adapter(
        by_api(settings, history=history), GET, {"activity_nr": "700000001"}
    )
    first, second = result.data["violations"]
    assert (first["fine_usd"], first["last_event"]) == (4500.5, "informal_settlement")
    assert first["rule"] == "29 CFR 1926.501"
    assert "last_event" not in second
    refused = await call_adapter(by_api(settings, status=500), GET, {"activity_nr": "700000001"})
    assert len(refused.data["violations"]) == 2
    assert "could not be read" in refused.data["note"]


async def test_a_search_too_long_for_the_publisher_stops_before_the_network(settings) -> None:
    seen: list = []
    with pytest.raises(InvalidOptions, match="fewer words"):
        await call_adapter(
            by_api(settings, seen=seen), SEARCH, OLD | {"company_name": "a b " * 29 + "c"}
        )
    assert seen == []


async def test_a_deleted_violation_does_not_come_back_through_its_history(settings) -> None:
    history = [step("01001", "Z", "2013-04-01", "9000"), step("01003", "Z", "2013-04-01", "9000")]
    result = await call_adapter(by_api(settings, history=history), SEARCH, OLD)
    row = result.data["inspections"][0]
    assert (row["violation_count"], row["total_current_penalty"]) == (2, 4500.5)


async def test_the_key_stays_out_of_the_answer_and_the_log(settings, caplog) -> None:
    with caplog.at_level("INFO"):
        result = await call_adapter(by_api(settings), SEARCH, OLD)
    assert KEY not in result.model_dump_json()
    assert KEY not in caplog.text


async def test_no_older_inspection_is_an_empty_answer(settings) -> None:
    adapter = by_api(settings, visits=[])
    result = await call_adapter(adapter, SEARCH, OLD)
    assert (result.data["inspections"], result.page.next_cursor) == ([], None)
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, GET, {"activity_nr": "1"})


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        ({"visits": [{"id": 1}]}, UpstreamError, "changed its OSHA table"),
        ({"visits": [VISIT | {"site_state": "TX"}]}, UpstreamError, "did not apply"),
        ({"violations": [told("1", "S", "1", activity_nr=5)]}, UpstreamError, "did not apply"),
        ({"violations": [told("1", "S", "lots")]}, UpstreamError, "not a number"),
        ({"status": 401}, InvalidOptions, "refused the key"),
        ({"status": 500}, UpstreamError, "500"),
    ],
)
async def test_a_foreign_reply_is_an_error(settings, changes, error, message) -> None:
    with pytest.raises(error, match=message):
        await call_adapter(by_api(settings, **changes), SEARCH, OLD)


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


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"company_name": "--"},
        {"state": "ZZ"},
        {"state": "OH", "limit": 51},
        {"state": "OH", "naics": "2381609"},
        {"state": "OH", "opened_from": "2026-02-01", "opened_to": "2026-01-01"},
    ],
)
def test_bad_options_stop_before_the_network(options) -> None:
    with pytest.raises(ValidationError):
        osha.InspectionSearch.model_validate(options)


async def test_pin_old_fields_stay_beside_the_new_ones(settings) -> None:
    result = await call_adapter(by_files(settings), SEARCH, {"state": "OH"})
    assert (result.data["inspections_indexed"], result.data["violations_indexed"]) == (4, 3)
    # Several parts of each file are read now, so no single part can be named.
    assert result.data["inspection_chunk"] is None and result.data["violation_chunk"] is None
    assert "inspection_chunk" in result.data["note"]
    labels = [one.labels for one in result.primitives]
    assert all({"osha_inspection", "statutory"} <= set(one) for one in labels)
    assert [("has_violations" in one) for one in labels] == [True, False, False]


OLD_SEARCH, OLD_GET = "osha-enforcement:inspections.search", "osha-enforcement:inspections.get"
OLD_ROW = set(
    "inspection_number company street city state zip owner naics employees_at_site opened closed "
    "reason scope subject violations_known violations violations_by_type fines_usd "
    "first_fines_usd record_url".split()
)


async def test_pin_the_old_provider_answers_from_the_files_without_a_key(settings) -> None:
    blobs = files()
    found = await call(
        settings, lambda r: ranged(r, blobs), OLD_SEARCH, company="Acme Roofing", limit=2
    )
    first, second = found.data["inspections"]
    assert set(first) >= OLD_ROW
    assert first["inspection_number"] == "700000001" and first["employees_at_site"] is None
    assert (first["violations"], first["fines_usd"], first["first_fines_usd"]) == (2, 4500.5, 18000)
    assert (second["company"], second["employees_at_site"]) == ("ACME ROOFING OF TEXAS", "12")
    assert found.data["count"] == 2 and found.data["more_may_follow"] is True
    assert "never means a clean record" in found.data["incomplete"]
    assert "fines_usd is what is due now" in found.data["note"]
    assert "chunk" not in found.data["note"] and found.page.next_cursor == "2"
    event = found.primitives[0]
    assert (event.id, event.provider) == ("osha-enforcement:700000001", "osha-enforcement")
    assert event.identifiers == {"inspection_number": "700000001"}
    assert event.attributes["fines_usd"] == 4500.5

    last = await call(
        settings, lambda r: ranged(r, blobs), OLD_SEARCH, company="Acme Roofing", offset=2
    )
    assert [row["inspection_number"] for row in last.data["inspections"]] == ["700000005"]
    assert "PERGAMON_DOL_API_KEY" in last.data["note"]  # Older years were asked and not read.
    recent = await call(
        settings, lambda r: ranged(r, blobs), OLD_SEARCH, state="oh", opened_from="2024-01-01"
    )
    assert recent.data["count"] == 3 and "PERGAMON_DOL_API_KEY" not in recent.data["note"]

    one = await call(settings, lambda r: ranged(r, blobs), OLD_GET, inspection_number="700000001")
    assert set(one.data["inspection"]) >= OLD_ROW
    assert [v["fine_usd"] for v in one.data["violations"]] == [4500.5, None]


async def test_pin_the_old_provider_goes_on_with_the_older_years(settings) -> None:
    blobs = files()
    asked: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "data.dol.gov":
            return ranged(request, blobs)
        if "/inspection/" not in request.url.path:
            return httpx.Response(204)
        asked.append(dict(request.url.params))
        row = {name.lower(): value for name, value in VISITS[0][0].items()}
        return httpx.Response(200, json={"data": [row | {"open_date": "2014-05-01"}]})

    keyed = settings.model_copy(update={"dol_api_key": KEY})
    found = await call(keyed, handler, OLD_SEARCH, state="OH", offset=3, limit=3)
    numbers = [row["inspection_number"] for row in found.data["inspections"]]
    assert numbers == ["700000005", "900000009"]
    assert (asked[0]["limit"], asked[0]["offset"]) == ("2", "0")
    assert found.data["inspections"][1]["violations_known"] is False
    assert found.data["more_may_follow"] is False and found.page.next_cursor is None
    assert [one.id for one in found.primitives] == [f"osha-enforcement:{n}" for n in numbers]
