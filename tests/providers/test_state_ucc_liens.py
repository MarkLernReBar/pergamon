"""UCC liens in Colorado, Oregon, Connecticut and New York City, with made-up companies."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers import state_ucc_liens as module
from pergamon.providers.state_ucc_liens import StateUccSearchInput, build_adapters

CO, OR, CT, NY = module._HOSTS.values()


def day(text: str) -> str:
    return f"{text}T00:00:00.000"


def co_filing(file: int, first: int, filed: str, **over: Any) -> dict[str, Any]:
    return {
        "fileid": str(file),
        "transactionid": f"2026{file:07d}",
        "masterdocumentid": f"2026{first:07d}",
        "transactiontype": "Initial Filing" if file == first else "Amendment",
        "documenttype": "UCC financing statement" if file == first else "UCC amendment",
        "filingtype": "ucc",
        "filingdate": day(filed),
        "lapsedate": day("2031-03-01"),
        "terminationflag": False,
        **over,
    }


def co_party(file: int, name: str | None, **over: Any) -> dict[str, Any]:
    return {
        "fileid": str(file),
        "recordstatus": "active",
        "organizationname": name,
        "firstname": None,
        "lastname": None,
        "address1": "1 Example St",
        "city": "Denver",
        "state": "CO",
        "zipcode": "80202",
        "assignor": "0",
        **over,
    }


def or_party(number: str, side: str, name: str, **over: Any) -> dict[str, Any]:
    return {
        "lien_type": "UCC",
        "original_file_number": number.partition("-")[0],
        "file_number": number,
        "file_type": "AMENDMENT" if "-" in number else "INITIAL",
        "filing_date": day("2026-11-05"),
        "lapse_date": day("2031-11-05"),
        "party_type": side,
        "entity_type": "ORG",
        "entity": name,
        "mail_addr_1": "2 Example St",
        "city_descr": "SALEM" if side == "DB" else "DALLAS",
        "st_cd_txt": "OR" if side == "DB" else "TX",
        "zip_code_txt": "97301",
        "image_link": None,
        **over,
    }


def or_lender(number: str, filed: str, name: str, **over: Any) -> dict[str, Any]:
    return {
        "lt_cd": "UCC",
        "filenumber": number,
        "filing_date": day(filed),
        "lapse_date": day("2031-01-01"),
        "secured_party": name,
        "city": "DALLAS",
        "state": "TX",
        "image_link": None,
        **over,
    }


def ct_lien(number: str, filed: str, debtor: str | None, **over: Any) -> dict[str, Any]:
    return {
        "id_lien_flng_nbr": number,
        "id_ucc_flng_nbr": number,
        "lien_status": "Active",
        "cd_flng_type": "ORIG FIN STMT",
        "tx_lien_descript": "OFS",
        "debtor_nm_bus": debtor,
        "debtor_nm_first": None,
        "debtor_nm_mid": None,
        "debtor_nm_last": None,
        "debtor_ad_str1": "3 Example St",
        "debtor_ad_city": "Danbury",
        "debtor_ad_state": "CT",
        "debtor_ad_zip": "06810",
        "sec_party_nm_bus": "Sample Tractor Credit Corp",
        "sec_party_nm_first": None,
        "sec_party_nm_mid": None,
        "sec_party_nm_last": None,
        "dt_accept": day(filed),
        "dt_lapse": day("2031-09-10"),
        **over,
    }


def ny_filing(document: str, kind: str, filed: str, **over: Any) -> dict[str, Any]:
    return {
        "document_id": document,
        "crfn": f"C{document}",
        "doc_type": kind,
        "recorded_datetime": day(filed),
        "ucc_collateral": "F",
        "file_nbr": None,
        **over,
    }


def ny_party(document: str, side: str, name: str) -> dict[str, Any]:
    return {
        "document_id": document,
        "party_type": side,
        "name": name,
        "address_1": "4 Example St",
        "city": "BROOKLYN" if side == "1" else "DALLAS",
        "state": "NY",
        "zip": "11201",
    }


def ny_reference(document: str, **target: str) -> dict[str, Any]:
    return {"document_id": document, "crfn": None, "doc_id_ref": None, "file_nbr": None, **target}


TABLES: dict[str, list[dict[str, Any]]] = {
    module._CO_FILINGS: [
        co_filing(1, 1, "2026-01-05"),
        co_filing(2, 1, "2026-04-01"),
        co_filing(3, 3, "2026-02-01"),
        co_filing(
            4, 3, "2026-05-01", terminationflag=True, documenttype="UCC amendment-termination"
        ),
        co_filing(5, 5, "2026-03-01"),
        co_filing(6, 6, "2026-06-01", lapsedate=None, documenttype="IRS tax lien"),
    ],
    module._CO_DEBTORS: [
        co_party(1, "OAK STREET MILLWORK, INC.", recordstatus="inactive"),
        co_party(2, "OAK STREET MILLWORK LLC", city="Golden"),
        co_party(3, "Oak Street Millwork L.L.C."),
        co_party(5, None, firstname="JANE", lastname="SAMPLE"),
        co_party(6, "B. & F. MACHINE CO"),
    ],
    module._CO_SECURED: [
        co_party(1, "SAMPLE TRACTOR CREDIT CORPORATION", city="Dallas"),
        co_party(3, "FIRST EXAMPLE BANK", recordstatus="inactive"),
        co_party(4, "FIRST EXAMPLE BANK", assignor="1"),
        co_party(5, "SAMPLE TRACTOR CREDIT CORPORATION", city="Dallas"),
        co_party(6, "Example Tax Office"),
    ],
    module._CO_COLLATERAL: [
        {
            "fileid": "1",
            "recordstatus": "active",
            "collateraldescription": "Loader",
            "additionalcollateraldescription": "Serial 12",
        }
    ],
    module._OR_FILINGS: [
        or_party("700", "DB", "MAPLE FARMS, LLC"),
        or_party("700", "DB", "SAMPLE, JANE", entity_type="IND"),
        or_party("700", "SP", "SAMPLE TRACTOR CREDIT CORPORATION"),
        or_party("710", "DB", "SAMPLE, JOHN", entity_type="IND"),
        or_party("710", "SP", "SAMPLE TRACTOR CREDIT CORPORATION"),
        or_party("500-2", "DB", "MAPLE BAKERY INC"),
        or_party("500-2", "SP", "FIRST EXAMPLE BANK"),
    ],
    module._OR_SECURED: [
        or_lender("700", "2026-11-05", "SAMPLE TRACTOR CREDIT CORPORATION"),
        or_lender("710", "2026-11-05", "SAMPLE TRACTOR CREDIT CORPORATION"),
        or_lender("500", "2021-02-03", "FIRST EXAMPLE BANK"),
        or_lender("400", "2020-06-07", "SAMPLE TRACTOR CREDIT CORPORATION"),
    ],
    module._CT_LIENS: [
        ct_lien("0000000901", "2026-09-10", "ELM EXCAVATING LLC"),
        ct_lien("0000000901", "2026-09-10", "ELM HOLDINGS LLC"),
        ct_lien("0000000902", "2026-09-11", None, debtor_nm_first="JANE", debtor_nm_last="SAMPLE"),
    ],
    module._NY_FILINGS: [
        ny_filing("2026100100001001", "INIT", "2026-10-02"),
        ny_filing("2026110100001001", "ASGN", "2026-11-01"),
        ny_filing("2026100200001001", "INIT", "2026-10-03"),
        ny_filing("2026100300001001", "INIC", "2026-10-04", ucc_collateral="C"),
        ny_filing("2015010100001001", "INIT", "2015-01-02"),
        ny_filing("FT_1000000000001", "INIT", "1999-01-02", crfn=None, file_nbr="99PN00001"),
        ny_filing("FT_1000000000002", "TERM", "2001-01-02", crfn=None, file_nbr="01PN00002"),
    ],
    module._NY_PARTIES: [
        ny_party("2026100100001001", "1", "BIRCH BUILDERS, INC"),
        ny_party("2026100100001001", "1", "BIRCH BUILDERS, INC"),
        ny_party("2026100100001001", "2", "SAMPLE TRACTOR CREDIT CORP"),
        ny_party("2026110100001001", "1", "BIRCH BUILDERS, INC"),
        ny_party("2026110100001001", "2", "SAMPLE TRACTOR CREDIT CORP"),
        ny_party("2026110100001001", "3", "SECOND EXAMPLE BANK"),
        ny_party("2026100200001001", "1", "BIRCH, JANE"),
        ny_party("2026100200001001", "2", "SAMPLE TRACTOR CREDIT CORP"),
        ny_party("2026100300001001", "1", "BIRCH TENANTS CORP"),
        ny_party("2026100300001001", "2", "FIRST EXAMPLE BANK"),
        ny_party("2015010100001001", "1", "CEDAR REALTY LLC"),
        ny_party("2015010100001001", "2", "FIRST EXAMPLE BANK"),
        ny_party("FT_1000000000001", "1", "PINE DELI CORP"),
        ny_party("FT_1000000000001", "2", "FIRST EXAMPLE BANK"),
        ny_party("FT_1000000000002", "1", "PINE DELI CORP"),
    ],
    module._NY_REFERENCES: [
        ny_reference("2026110100001001", crfn="C2026100100001001"),
        ny_reference("FT_1000000000002", doc_id_ref="FT_1000000000001", file_nbr="99PN00001"),
        ny_reference("FT_1000000000001", doc_id_ref="FT_1000000000001", file_nbr="99PN00001"),
    ],
}


class Portals:
    """Answers the query language of the four portals from the rows above through SQLite."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.execute("pragma case_sensitive_like = on")
        self.asked: list[tuple[str, str]] = []
        self.down: dict[str, httpx.Response] = {}
        for table, rows in TABLES.items():
            columns = list(dict.fromkeys(name for row in rows for name in row))
            self.db.execute(f'create table "{table}" (rid, {",".join(columns)})')
            for number, row in enumerate(rows):
                marks = ",".join("?" * (len(row) + 1))
                self.db.execute(
                    f'insert into "{table}" (rid,{",".join(row)}) values ({marks})',
                    [number, *row.values()],
                )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host in self.down:
            return self.down[request.url.host]
        found = re.fullmatch(r"/resource/([a-z0-9-]+)\.json", request.url.path)
        assert found
        self.asked.append((found[1], request.url.params["$query"]))
        if found[1] in self.down:
            return self.down[found[1]]
        source = f'"{found[1]}"'
        for step in request.url.params["$query"].replace(":id", "rid").split(" |> "):
            head, *rest = re.split(r" (where|order by|group by|limit) ", f"{step} ", maxsplit=1)
            source = f"({head} from {source} {' '.join(rest)})"
        cursor = self.db.execute(f"select * from {source}")
        names = [column[0] for column in cursor.description]
        return httpx.Response(
            200,
            json=[
                {
                    name: bool(value) if name == "terminationflag" else str(value)
                    for name, value in zip(names, row, strict=True)
                    if value is not None
                }
                for row in cursor.fetchall()
            ],
        )


@pytest.fixture
def portals(monkeypatch: pytest.MonkeyPatch) -> Portals:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    return Portals()


async def ask(handler: Any, **options: Any) -> Any:
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    (adapter,) = build_adapters(settings, http)
    try:
        return await call_adapter(adapter, "filings.search", options)
    finally:
        await http.close()


def numbers(result: Any) -> list[str]:
    return [row["filing_number"] for row in result.data["filings"]]


@pytest.mark.parametrize("typed", ["Oak Street Millwork Inc.", "oak street millwork, llc"])
async def test_colorado_gives_one_entry_a_lien_whatever_the_ending(
    portals: Portals, typed: str
) -> None:
    result = await ask(portals, state="Colorado", debtor=typed)
    assert numbers(result) == ["20260000003", "20260000001"] and result.data["total"] == 2
    ended, open_ = result.data["filings"]
    assert open_["debtors"] == ["OAK STREET MILLWORK LLC"], "a changed name is not given"
    assert open_["filed_date"] == "2026-01-05" and open_["last_filed"] == "2026-04-01"
    assert open_["debtor_city"] == "Golden" and open_["lapse_date"] == "2031-03-01"
    assert open_["secured_party"] == "SAMPLE TRACTOR CREDIT CORPORATION"
    assert open_["collateral"] == "Loader. Serial 12"
    assert open_["terminated"] is False and "lapse_label" not in open_
    assert len(open_["filings"]) == 2
    assert ended["terminated"] is True, "a later filing ends the lien"
    assert ended["lapse_label"].startswith("A termination was filed on 2026-05-01.")
    assert ended["secured_parties"] == ["FIRST EXAMPLE BANK"]
    item = result.primitives[0]
    assert item.kind == "filing" and item.filed_at.date().isoformat() == "2026-02-01"


async def test_initials_and_a_missing_lapse_date(portals: Portals) -> None:
    result = await ask(portals, state="CO", debtor="B & F Machine Company")
    (lien,) = result.data["filings"]
    assert lien["name_match"] == "same_but_ending_or_short_form"
    assert "lapse_date" not in lien and "no lapse date" in lien["lapse_label"]


async def test_the_number_of_a_later_filing_finds_the_lien(portals: Portals) -> None:
    assert numbers(await ask(portals, state="CO", file_number="20260000004")) == ["20260000003"]
    assert numbers(await ask(portals, state="OR", file_number="500-2")) == ["500"]
    assert numbers(await ask(portals, state="NY", file_number="C2026110100001001")) == [
        "C2026100100001001"
    ]


@pytest.mark.parametrize(
    ("state", "found"),
    [
        ("CO", ["20260000001"]),
        ("OR", ["700", "400"]),
        ("CT", ["0000000901"]),
        ("NY", ["C2026100100001001"]),
    ],
)
async def test_a_lender_search_leaves_private_persons_out(
    portals: Portals, state: str, found: list[str]
) -> None:
    result = await ask(portals, state=state, secured_party="Sample Tractor Credit")
    assert numbers(result) == found and result.data["total"] == len(found)
    assert "JANE" not in str(result.data) and "JOHN" not in str(result.data)


async def test_all_registers_merge_newest_first(portals: Portals) -> None:
    result = await ask(portals, secured_party="Sample Tractor")
    assert [row["state"] for row in result.data["filings"]] == ["OR", "NY", "CT", "CO", "OR"]
    assert result.data["totals_by_state"] == {"CO": 1, "OR": 2, "CT": 1, "NY": 1}
    assert result.data["total"] == 5 and result.page.next_cursor is None
    pages = [
        await ask(portals, secured_party="Sample Tractor", limit=2, offset=offset)
        for offset in (0, 2, 4)
    ]
    assert sum((numbers(page) for page in pages), []) == numbers(result)
    assert [page.page.next_cursor for page in pages] == ["2", "4", None]


async def test_a_person_named_by_number_stays_unnamed(portals: Portals) -> None:
    for state, number in (("CO", "20260000005"), ("CT", "0000000902")):
        (lien,) = (await ask(portals, state=state, file_number=number)).data["filings"]
        assert "private person" in lien["debtor_label"] and "debtor" not in lien
        assert "JANE" not in str(lien)


async def test_a_city_and_dates_list_companies_only(portals: Portals) -> None:
    result = await ask(portals, state="CO", city="denver", filed_from="2026-02-01")
    assert numbers(result) == ["20260000006", "20260000003"]
    result = await ask(portals, state="CO", filed_from="2026-03-01")
    assert numbers(result) == ["20260000006"]
    result = await ask(portals, state="CO", secured_party="Sample Tractor", city="Golden")
    assert numbers(result) == [], "the filing that names the lender gives no debtor in Golden"
    result = await ask(portals, state="NY", filed_from="2010-01-01", city="Brooklyn")
    assert numbers(result) == ["C2026100100001001", "C2015010100001001"]


async def test_oregon_says_that_it_names_few_debtors(portals: Portals) -> None:
    result = await ask(portals, state="OR", debtor="Maple Farms")
    (lien,) = result.data["filings"]
    assert lien["debtors"] == ["MAPLE FARMS, LLC"] and "private person" in lien["debtor_label"]
    empty = await ask(portals, state="OR", debtor="Willow Works")
    assert empty.data["filings"] == []
    assert "says nothing about older liens" in empty.data["coverage"]["OR"]
    assert "does not prove" in empty.data["note"]
    (older,) = (await ask(portals, state="OR", debtor="Maple Bakery")).data["filings"]
    assert older["filed_date"] == "2021-02-03", "the first filing is in the other table"
    lender = await ask(portals, state="OR", secured_party="Sample Tractor", filed_to="2021-01-01")
    assert "only for last month" in lender.data["filings"][0]["debtor_label"]


async def test_new_york_ties_later_filings_to_the_lien(portals: Portals) -> None:
    result = await ask(portals, state="New York City", debtor="Birch")
    assert numbers(result) == ["C2026100300001001", "C2026100100001001"]
    lien = result.data["filings"][1]
    assert lien["secured_parties"] == ["SAMPLE TRACTOR CREDIT CORP", "SECOND EXAMPLE BANK"]
    assert [one["document"] for one in lien["filings"]] == [
        "UCC financing statement",
        "UCC assignment",
    ]
    held = await ask(portals, state="NY", secured_party="Second Example Bank")
    assert numbers(held) == ["C2026100100001001"]
    both = await ask(portals, state="NY", debtor="Birch", secured_party="Second Example Bank")
    assert numbers(both) == ["C2026100100001001"]
    (ended,) = (await ask(portals, state="NY", debtor="Pine Deli")).data["filings"]
    assert ended["filing_number"] == "99PN00001" and ended["terminated"] is True
    (old,) = (await ask(portals, state="NY", debtor="Cedar Realty")).data["filings"]
    assert "last five years" in old["lapse_label"] and "terminated" not in old


async def test_a_cut_search_gives_no_total(
    portals: Portals, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "_POOL", 1)
    result = await ask(portals, state="CO", debtor="Oak Street Millwork")
    assert result.data["total"] is None and "no total" in result.data["coverage"]["CO"]


async def test_a_register_that_fails_is_named(portals: Portals) -> None:
    portals.down[OR] = httpx.Response(400, json={"message": "no such column"})
    result = await ask(portals, debtor="Oak Street Millwork")
    assert set(result.data["state_errors"]) == {"OR"} and result.data["total"] is None
    assert result.data["note"].startswith("OR could not be read, so nothing is known there.")
    with pytest.raises(UpstreamError):
        await ask(portals, state="OR", debtor="Oak Street Millwork")
    portals.down[CO] = httpx.Response(429, json={})
    with pytest.raises(UpstreamRateLimited, match="PERGAMON_SOCRATA_APP_TOKEN"):
        await ask(portals, state="CO", debtor="Oak Street Millwork")


@pytest.mark.parametrize("state", ["CO", "OR", "CT", "NY", None])
@pytest.mark.parametrize("reply", [{"error": "x"}, [{"foreign": "row"}]])
async def test_a_foreign_reply_is_an_error(state: str | None, reply: Any) -> None:
    with pytest.raises(UpstreamError):
        await ask(lambda _: httpx.Response(200, json=reply), state=state, debtor="Acme")


async def test_connecticut_refuses_what_is_not_a_town(portals: Portals) -> None:
    with pytest.raises(InvalidOptions):
        await ask(portals, state="CT", city="06810")
    both = await ask(portals, file_number="FT_1000000000002")
    assert numbers(both) == ["99PN00001"]
    assert both.data["coverage"]["CT"].startswith("Not searched")


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"state": "OH", "debtor": "Acme"},
        {"debtor": "& ,"},
        {"debtor": "Acme", "offset": 150, "limit": 100},
        {"filed_from": "2026-02-01", "filed_to": "2026-01-01"},
    ],
)
def test_input_validation(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StateUccSearchInput(**options)


def test_a_state_can_be_written_out() -> None:
    assert StateUccSearchInput(state="New York City", debtor="Acme").state == "NY"
    assert StateUccSearchInput(state="or", debtor="Acme").state == "OR"


async def test_pin_the_kind_of_a_filing_stays(portals: Portals) -> None:
    """One lien is one row now. The old kind stands on it and on each of its filings."""
    result = await ask(portals, state="CO", debtor="Oak Street Millwork")
    for lien in result.data["filings"]:
        assert lien["transaction_type"] == "Initial Filing"
        kinds = [one["transaction_type"] for one in lien["filings"]]
        assert kinds == ["Initial Filing", "Amendment"]
    (lien,) = (await ask(portals, state="CT", debtor="Elm Excavating")).data["filings"]
    assert lien["transaction_type"]
    (lien,) = (await ask(portals, state="OR", debtor="Maple Farms")).data["filings"]
    assert "transaction_type" in lien
    lien = (await ask(portals, state="NY", debtor="Birch Builders")).data["filings"][0]
    assert lien["filing_type"] == "INIT"
    assert lien["filing_type_name"] == "UCC financing statement"


async def test_pin_a_date_filter_says_which_day_counts(portals: Portals) -> None:
    result = await ask(portals, state="CO", city="Denver", filed_from="2026-01-01")
    assert "first filed" in result.data["note"]


async def test_pin_x5_a_failed_register_makes_the_answer_partial(portals: Portals) -> None:
    portals.down["data.oregon.gov"] = httpx.Response(503)
    result = await ask(portals, debtor="Maple")
    assert result.partial is True and result.data["total"] is None


async def test_x6_paging_every_state_ends_before_a_page_that_is_refused(
    portals: Portals, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved calls that page without a state met an error. The limit is now said in advance."""
    schema = module.StateUccSearchInput.model_json_schema()["properties"]
    assert "Set state to page further" in schema["offset"]["description"]
    monkeypatch.setattr(module, "_MAX_MERGED", 4)
    first = await ask(portals, secured_party="Sample Tractor", limit=2)
    assert first.page.next_cursor == "2" and "needs a state" not in first.data["note"]
    second = await ask(portals, secured_party="Sample Tractor", limit=2, offset=2)
    assert second.data["total"] == 5 and second.page.next_cursor is None
    assert "needs a state" in second.data["note"]


@pytest.mark.parametrize(
    ("table", "options", "missing"),
    [
        (module._CO_COLLATERAL, {"state": "CO", "debtor": "Oak Street Millwork"}, "collateral"),
        (module._CO_SECURED, {"state": "CO", "debtor": "Oak Street Millwork"}, "secured parties"),
        (module._NY_REFERENCES, {"state": "NY", "debtor": "Cedar Realty"}, "terminations"),
        (module._OR_SECURED, {"state": "OR", "debtor": "Maple Bakery"}, "first filings"),
    ],
)
async def test_x5_a_second_table_that_fails_keeps_the_liens(
    portals: Portals, table: str, options: dict[str, Any], missing: str
) -> None:
    """The liens were found. Only what the failed table adds is unknown."""
    before = await ask(portals, **options)
    portals.down[table] = httpx.Response(403, text="Forbidden")
    result = await ask(portals, **options)
    assert before.data["count"] and set(numbers(before)) <= set(numbers(result))
    [told] = result.data["not_read"].values()
    assert missing in told and told in result.data["note"]
    assert result.partial and result.cache_ttl_seconds == 0 and "state_errors" not in result.data
    assert "do not hold the first filing" not in str(result.data["filings"])


async def test_an_oregon_lien_without_its_first_filing_gives_no_original_number(
    portals: Portals,
) -> None:
    """The list of lenders gives only a file number, which can be of a later filing."""
    asked = {"state": "OR", "secured_party": "Sample Tractor", "filed_to": "2021-01-01"}
    (lien,) = (await ask(portals, **asked)).data["filings"]
    assert lien["filing_number"] and "original_file_number" not in lien
    (lien,) = (await ask(portals, state="OR", debtor="Maple Farms")).data["filings"]
    assert lien["original_file_number"] == lien["filing_number"] == "700"


async def test_a_date_filter_needs_the_older_first_filings(portals: Portals) -> None:
    """Without them nobody knows the day of an older lien, so there is no answer and no 'none'."""
    asked = {"state": "OR", "debtor": "Maple Bakery", "filed_to": "2022-01-01"}
    assert numbers(await ask(portals, **asked)) == ["500"]
    portals.down[module._OR_SECURED] = httpx.Response(403, text="Forbidden")
    with pytest.raises(UpstreamError):
        await ask(portals, **asked)
