from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.errors import (
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import state_companies as module
from pergamon.providers.state_companies import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research

SEARCH, GET, PEOPLE = "companies.search", "companies.get", "principals.search"
NY, OR, CO = "data.ny.gov", "data.oregon.gov", "data.colorado.gov"


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Clock:
        return cls(2026, 12, 25, 12, tzinfo=tz or UTC)


def day(text: str) -> str:
    return f"{text}T00:00:00.000"


def place(prefix: str, *values: str, zip_name: str = "zip", line: str = "_address_") -> dict:
    """Two street lines, city, state and ZIP code under one prefix. A dash is an empty cell."""
    names = (f"{line}1", f"{line}2", "city", "state", zip_name)
    if line == "_address_":
        names = (*names[:2], *(f"_{name}" for name in names[2:]))
    return {f"{prefix}{n}": v for n, v in zip(names, values, strict=True) if v != "-"}


def ny(number: int, name: str, filed: str, **over: Any) -> dict[str, Any]:
    return {
        "dos_id": str(number),
        "current_entity_name": name,
        "initial_dos_filing_date": day(filed),
        "county": "Kings",
        "jurisdiction": "New York",
        "entity_type": "DOMESTIC LIMITED LIABILITY COMPANY",
        **over,
    }


def paper(number: int, film: str, filed: str, document: str, name: str, **over: Any) -> dict:
    return {
        "corpid_num": str(number),
        "film_num": film,
        "date_filed": day(filed),
        "documenttype": document,
        "corp_name": name,
        **over,
    }


def ny_place(number: int, film: str, filed: str, kind: str | None, name: str, *spot: str) -> dict:
    names = ("addr1", "addr2", "city", "state", "zip5")
    return {
        "corpid_num": str(number),
        "film_num": film,
        "date_filed": day(filed),
        "addr_type": kind,
        "name": name,
        **{n: v for n, v in zip(names, spot, strict=False) if v != "-"},
    }


def oregon(number: int, name: str, filed: str, kind: str, **over: Any) -> dict[str, Any]:
    return {
        "registry_number": str(number),
        "business_name": name,
        "entity_type": "DOMESTIC LIMITED LIABILITY COMPANY",
        "registry_date": f"{filed}T09:30:00.000",
        "associated_name_type": kind,
        **over,
    }


def spot(street: str, city: str, code: str, state: str = "OR") -> dict[str, str]:
    return {"address": street, "city": city, "state": state, "zip": code}


def person(first: str, last: str, middle: str | None = None) -> dict[str, Any]:
    return {"first_name": first, "last_name": last, "middle_name": middle}


def co(number: int, name: str, formed: str, status: str = "Good Standing", **over: Any) -> dict:
    return {
        "entityid": str(number),
        "entityname": name,
        "entityformdate": day(formed),
        "entitystatus": status,
        "entitytype": "DLLC",
        "jurisdictonofformation": "CO",
        **over,
    }


def co_place(prefix: str, *values: str) -> dict[str, str]:
    return place(prefix, *values, zip_name="zipcode", line="address")


OFFICE, AGENT = "PRINCIPAL PLACE OF BUSINESS", "REGISTERED AGENT"
OR_PARTY = (
    "registry_number business_name entity_type registry_date associated_name_type first_name "
    "middle_name last_name suffix not_of_record_entity entity_of_record_reg_number "
    "entity_of_record_name address_continued city state"
).split()
FIVE = ("address_1", "address_2", "city", "state", "zip")
# The columns of the live tables that the module can read. An unknown column is an error here too.
COLUMNS: dict[str, list[str]] = {
    "n9v6-gdp6": [
        *"dos_id current_entity_name initial_dos_filing_date county jurisdiction".split(),
        *"entity_type dos_process_name chairman_name registered_agent_name location_name".split(),
        *(
            f"{block}_{part}"
            for block in ("dos_process", "chairman", "registered_agent", "location")
            for part in FIVE
        ),
    ],
    "63wc-4exh": (
        "corpid_num film_num date_filed eff_date dis_eff_date for_inc_date entitytype documenttype "
        "law corp_name fict_name cnty_prin_ofc juris"
    ).split(),
    "3gg2-jgnp": "corpid_num film_num date_filed mod_cert_code status".split(),
    "2tms-hftb": (
        "corpid_num film_num date_filed addr_type name addr1 addr2 city state zip5 zip4 country"
    ).split(),
    "kiwr-v7e8": "corpid_num film_num date_filed stock_num_shrs stock_type stock_val_shr".split(),
    "k4vb-judh": (
        "filing_type dos_id filing_date film_num corp_name filer_name filer_addr1 filer_addr2 "
        "filer_city filer_state filer_zip5 filer_country"
    ).split(),
    "tckn-sxa6": [*OR_PARTY, "address", "zip", "jurisdiction", "business_details"],
    "esjy-u4fc": [*OR_PARTY, "address_", "zip_code"],
    "8kyv-b2kw": [*OR_PARTY, "address", "zip_code", "nonprofit_type"],
    "6g49-bcrm": (
        "registry_number registry_date anniversary_date business_name e_type city state zip "
        "cityzip county"
    ).split(),
    "4ykn-tg5h": [
        *"entityid entityname entitystatus jurisdictonofformation entitytype".split(),
        *"agentfirstname agentmiddlename agentlastname agentsuffix".split(),
        *"agentorganizationname entityformdate".split(),
        *(
            f"{block}{part}"
            for block in ("principal", "mailing", "agentprincipal", "agentmailing")
            for part in ("address1", "address2", "city", "state", "zipcode", "country")
        ),
    ],
    "u7sb-g482": (
        "mastertradenameid tradenamedescription tradenameform effectivedate firstname middlename "
        "lastname suffix registrantorganization address1 address2 city state zipcode country "
        "mailingaddress1 mailingaddress2 mailingcity mailingstate mailingzipcode mailingcountry "
        "dateadded "
        "entitystatus entityformdate entityid"
    ).split(),
    "casm-dbbj": (
        "entityid transactionid historydes comment receiveddate effectivedate name"
    ).split(),
}
MONTHS = (
    "v44b-kxkg rzbk-bycp iqk5-vk9d 5qwt-pfng qnw2-qahx i8h7-mn6v 395d-muju 88m7-zvdw ddus-tiqp "
    "9vys-vbud tu37-gsxb fizx-mxwm"
).split()
COLUMNS |= {month: [*OR_PARTY, "address", "zip_code"] for month in MONTHS}
HOSTS = {
    **dict.fromkeys("n9v6-gdp6 63wc-4exh 3gg2-jgnp 2tms-hftb kiwr-v7e8 k4vb-judh".split(), NY),
    **dict.fromkeys(["tckn-sxa6", "esjy-u4fc", "8kyv-b2kw", "6g49-bcrm", *MONTHS], OR),
    **dict.fromkeys(["4ykn-tg5h", "u7sb-g482", "casm-dbbj"], CO),
}

BIENNIAL, ASSUMED = "BIENNIAL STATEMENT", "CERTIFICATE OF ASSUMED NAME"
TABLES: dict[str, list[dict[str, Any]]] = {
    "n9v6-gdp6": [
        ny(
            101,
            "OAK STREET BAKERY LLC",
            "2026-12-01",
            dos_process_name="C/O JANE SAMPLE",
            **place("dos_process", "1 Example Ave", "-", "Brooklyn", "NY", "11201"),
        ),
        ny(
            102,
            "O'BRIEN & SONS, INC.",
            "1999-01-05",
            county="New York",
            entity_type="DOMESTIC BUSINESS CORPORATION",
            chairman_name="PAT SAMPLE",
            registered_agent_name="SAMPLE AGENTS INC",
            location_name="O'BRIEN STORE",
            **place("chairman", "PAT SAMPLE", "-", "NEW YORK", "NY", "10118"),
            **place("registered_agent", "9 STATE ST", "-", "ALBANY", "NEW YORK", "12207"),
            **place("location", "350 FIFTH AVENUE", "FL 2", "NEW YORK", "NY", "10118"),
            **place("dos_process", "2 Law Way", "-", "Albany", "NY", "12207"),
        ),
        ny(
            103,
            "PINE FUNDING CORP.",
            "2026-11-01",
            county="New York",
            jurisdiction="DELAWARE",
            entity_type="FOREIGN BUSINESS CORPORATION",
            dos_process_name="PINE FUNDING CORP.",
            **place("dos_process", "350 5th Ave.", "Suite 7", "New York", "NY", "101181234"),
        ),
        ny(
            104,
            "ELM HELPERS",
            "2020-02-02",
            county="St. Lawrence",
            entity_type="DOMESTIC NOT-FOR-PROFIT CORPORATION",
            **place("dos_process", "87-50 69th Ave", "-", "St. Regis Falls", "NY", "12980"),
        ),
    ],
    "63wc-4exh": [
        paper(101, "a1", "2026-12-01", "ARTICLES OF ORGANIZATION", "OAK STREET BAKERY LLC"),
        paper(103, "a0", "2026-11-01", "APPLICATION OF AUTHORITY", "CEDAR LENDING CORP."),
        paper(103, "a9", "2026-11-20", "CERTIFICATE OF AMENDMENT", "PINE FUNDING CORP."),
        paper(
            201,
            "b1",
            "1980-03-04",
            "CERTIFICATE OF INCORPORATION",
            "BIRCH CAFE, INC.",
            entitytype="DOMESTIC BUSINESS CORPORATION",
        ),
        paper(
            201,
            "b3",
            "2010-05-06",
            "CERTIFICATE OF DISSOLUTION",
            "BIRCH DINER, INC.",
            entitytype="DOMESTIC BUSINESS CORPORATION",
            cnty_prin_ofc="Erie",
            juris="NEW YORK",
            eff_date=day("2010-05-07"),
            for_inc_date="03/04/1979",
            law="BCL 1003",
        ),
        paper(
            202,
            "c1",
            "1990-01-01",
            "APPLICATION OF AUTHORITY",
            "BIRCH TRUCKING LLC",
            entitytype="FOREIGN LIMITED LIABILITY COMPANY",
            dis_eff_date="10/23/2006",
        ),
        paper(102, "z1", "2005-01-01", ASSUMED, "BIRCH MARKET"),
        paper(201, "z2", "2015-01-01", ASSUMED, "SUNNY MART"),
        paper(299, "z3", "2015-01-01", ASSUMED, "BIRCH ONLY A BRAND"),
    ],
    "3gg2-jgnp": [
        {
            "corpid_num": "201",
            "film_num": "b1",
            "date_filed": day("1980-03-04"),
            "status": "Active",
        },
        {
            "corpid_num": "201",
            "film_num": "b2",
            "date_filed": day("2009-01-02"),
            "status": "Inactive",
        },
        {
            "corpid_num": "201",
            "film_num": "b3",
            "date_filed": day("2010-05-06"),
            "status": "Inactive",
        },
        {"corpid_num": "201", "film_num": "z2", "date_filed": day("2015-01-01"), "status": None},
        {
            "corpid_num": "202",
            "film_num": "c1",
            "date_filed": day("2006-10-23"),
            "status": "Inactive",
        },
    ],
    "2tms-hftb": [
        ny_place(102, "d1", "2015-01-01", "3", "ROB EXAMPLE", "5 Old Rd", "-", "ALBANY", "NY", "1"),
        ny_place(
            102,
            "d2",
            "2025-01-01",
            "3",
            "PAT SAMPLE",
            "350 Fifth Ave",
            "Fl 2",
            "NEW YORK",
            "NY",
            "10118",
        ),
        ny_place(102, "d2", "2025-01-01", "3", "Pat Q Sample", "350 Fifth Ave", "Fl 2"),
        ny_place(102, "d1", "2015-01-01", "1", "HART & SAMPLE LLP", "3 Law Way", "-", "Albany"),
        ny_place(102, "z1", "2005-01-01", None, "PAT SAMPLE", "9 Wrong St"),
        ny_place(
            201, "b2", "2009-01-02", "3", "JANE SAMPLE", "6 Lake St", "-", "BUFFALO", "NY", "14202"
        ),
        ny_place(201, "b2", "2009-01-02", "4", "", "6 Lake St", "-", "BUFFALO", "NY", "14202"),
        ny_place(201, "b2", "2009-01-02", "1", "THE CORPORATION", "6 Lake St", "-", "BUFFALO"),
        ny_place(201, "b2", "2009-01-02", "2", "HART & SAMPLE LLP", "3 Law Way", "-", "Albany"),
    ],
    "kiwr-v7e8": [
        {
            "corpid_num": "102",
            "film_num": film,
            "date_filed": day(filed),
            "stock_num_shrs": shares,
            "stock_type": "PAR VALUE",
            "stock_val_shr": "0.01",
        }
        for film, filed, shares in (("e1", "1999-01-05", "200"), ("e2", "2001-01-05", "5000"))
    ],
    "k4vb-judh": [
        {
            "dos_id": "101",
            "filing_type": "ARTICLES OF ORGANIZATION",
            "filing_date": day("2026-12-01"),
            "filer_name": "SAMPLE FILING CO",
            "filer_addr1": "8 Desk Rd",
            "filer_city": "ALBANY",
            "filer_state": "NY",
            "filer_zip5": "12207",
        },
        {
            "dos_id": "101",
            "filing_type": ASSUMED,
            "filing_date": day("2026-12-20"),
            "filer_name": "WRONG FILER",
        },
    ],
    "tckn-sxa6": [
        oregon(
            301,
            "FIR ROOFING LLC",
            "2026-11-10",
            OFFICE,
            jurisdiction="OREGON",
            business_details={"url": "https://register.example.org/301"},
            **spot("7 Pine St", "PORTLAND", "97205"),
        ),
        oregon(
            301,
            "FIR ROOFING LLC",
            "2026-11-10",
            AGENT,
            **person("JANE", "SAMPLE", "Q"),
            **spot("7 Pine Street", "PORTLAND", "97205"),
        ),
        oregon(
            301,
            "FIR ROOFING LLC",
            "2026-11-10",
            "MAILING ADDRESS",
            **person("JANE", "SAMPLE", "Q"),
            **spot("PO Box 7", "PORTLAND", "97205"),
        ),
        oregon(
            302,
            "OAK STREET GOODS",
            "2024-06-01",
            OFFICE,
            entity_type="ASSUMED BUSINESS NAME",
            **spot("8 Pine St", "PORTLAND", "97205"),
        ),
        oregon(
            302,
            "OAK STREET GOODS",
            "2024-06-01",
            "AUTHORIZED REPRESENTATIVE",
            entity_type="ASSUMED BUSINESS NAME",
            entity_of_record_name="FIR ROOFING LLC",
            entity_of_record_reg_number="301",
            **spot("7 Pine St", "PORTLAND", "97205"),
        ),
        oregon(
            303,
            "RIVER HELPERS",
            "2019-03-01",
            OFFICE,
            entity_type="DOMESTIC NONPROFIT CORPORATION",
            **spot("1 Main St", "SALEM", "97301"),
        ),
        oregon(
            304,
            "FAR AWAY INC.",
            "2026-11-10",
            AGENT,
            entity_type="FOREIGN BUSINESS CORPORATION",
            jurisdiction="WA",
            **person("LEE", "EXAMPLE"),
            **spot("7 Pine St", "PORTLAND", "97205"),
        ),
    ],
    "esjy-u4fc": [
        oregon(
            301,
            "FIR ROOFING LLC",
            "2026-11-10",
            "MEMBER",
            **person("SAM", "EXAMPLE"),
            address_="4 Home Ln",
            city="PORTLAND",
            state="OR",
            zip_code="97206",
        ),
        oregon(
            304,
            "FAR AWAY INC.",
            "2026-11-10",
            OFFICE,
            address_="2 Rain Rd",
            city="SEATTLE",
            state="WA",
            zip_code="98101",
        ),
    ],
    "tu37-gsxb": [
        oregon(301, "FIR ROOFING LLC", "2026-11-10", "MANAGER", **person("KIM", "EXAMPLE")),
    ],
    "8kyv-b2kw": [
        oregon(
            303,
            "RIVER HELPERS",
            "2019-03-01",
            "PRESIDENT",
            nonprofit_type="PUBLIC BENEFIT",
            **person("JANE", "SAMPLE"),
            address="1 Main St",
            city="SALEM",
            state="OR",
            zip_code="97301",
        ),
    ],
    "6g49-bcrm": [
        {
            "registry_number": number,
            "county": county,
            "cityzip": pair,
            "anniversary_date": day("2027-11-10"),
        }
        for number, county, pair in (
            ("301", "Multnomah", "PORTLAND-97205"),
            ("302", "Multnomah", "PORTLAND-97205"),
            ("303", "ERROR: #N/A", "SALEM-97301"),
        )
    ],
    "4ykn-tg5h": [
        co(
            401,
            "Aspen Tile LLC",
            "2026-12-02",
            **co_place("principal", "5 Peak Dr", "Unit 1", "Ft. Collins", "CO", "80521"),
            agentfirstname="Jane",
            agentlastname="Sample",
            agentorganizationname="Hart & Sample LLP",
            **co_place("agentprincipal", "5 Peak Drive", "Unit 1", "Fort Collins", "CO", "80521"),
            **co_place("agentmailing", "PO Box 5", "-", "Fort Collins", "CO", "80521"),
        ),
        co(
            402,
            "Aspen Rentals, Inc., Delinquent October 1, 2025",
            "2015-05-05",
            "Delinquent",
            entitytype="DPC",
            **co_place("principal", "5 Peak Dr", "Unit 9", "Denver", "CO", "80202"),
            agentorganizationname="Hart & Sample LLP",
        ),
        co(
            403,
            "Aspen Old Inc., Colorado Authority Terminated March 2, 2019",
            "2001-05-05",
            "Withdrawn",
            entitytype="FPC",
            jurisdictonofformation="DE",
            **co_place("mailing", "6 Peak Dr", "-", "Denver", "CO", "80202"),
        ),
        co(404, "Later Name LLC", "2018-08-08"),
        co(405, "Nobody's Agent Corp", "2018-01-01", "Registered Agent Resigned"),
    ],
    "u7sb-g482": [
        {
            "mastertradenameid": "501",
            "tradenamedescription": "Aspen Tile Outlet",
            "tradenameform": "Entity Type",
            "registrantorganization": "Aspen Tile LLC",
            "dateadded": day("2026-12-05"),
            "effectivedate": day("2026-12-04"),
            "entityid": "401",
            "entityformdate": day("2026-12-02"),
            **co_place("", "5 Peak Dr", "-", "Fort Collins", "CO", "80521"),
        },
        {
            "mastertradenameid": "502",
            "tradenamedescription": "Jane's Pies",
            "firstname": "Jane",
            "lastname": "Sample",
            "dateadded": day("2024-12-05"),
            "entityid": "",
            **co_place("", "12 Home Ct", "-", "Denver", "CO", "80202"),
        },
    ],
    "casm-dbbj": [
        {
            "entityid": number,
            "transactionid": f"t{line}",
            "historydes": document,
            "receiveddate": day(filed),
            "effectivedate": day(filed),
            "name": name,
            "comment": comment,
        }
        for line, (number, document, filed, name, comment) in enumerate(
            (
                ("401", "Articles of Organization", "2026-12-02", "Aspen Tile LLC", None),
                ("404", "Articles of Organization", "2018-08-08", "Aspen First LLC", None),
                ("404", "Statement of Change", "2020-08-08", "Later Name LLC", "New name"),
                ("404", "Statement of Trade Name", "2021-08-08", "Aspen Brand", None),
                ("404", "File Report", "2022-08-08", None, None),
            )
        )
    ],
}


def _hit(text: str | None, asked: str) -> bool:
    """The word index of the portal.

    Words are split at every mark and lose a final S. A web address stays one word.
    """

    def stems(value: str) -> list[str]:
        words = re.findall(r"[A-Z0-9]+(?:\.(?:COM|NET|ORG)\b)?", value.upper())
        return [re.sub("S$", "", word) for word in words]

    have = {*stems(text or "")}
    return all(word in have for word in stems(asked) if word)


class Portal:
    """Answers the query language of the three portals from the rows above through SQLite."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.execute("pragma case_sensitive_like = on")
        self.db.create_function("hit", 2, _hit)
        self.requests: list[httpx.Request] = []
        self.broken: dict[str, httpx.Response] = {}
        for table, columns in COLUMNS.items():
            self.db.execute(f'create table "{table}" ({",".join(columns)})')
            self.add(table, *TABLES.get(table, []))

    def add(self, table: str, *rows: dict[str, Any]) -> None:
        for row in rows:
            values = [json.dumps(v) if isinstance(v, dict) else v for v in row.values()]
            marks = ",".join("?" * len(values))
            self.db.execute(f'insert into "{table}" ({",".join(row)}) values ({marks})', values)

    def asked(self, table: str) -> list[str]:
        return [r.url.params["$query"] for r in self.requests if table in r.url.path]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        found = re.fullmatch(r"/resource/([a-z0-9-]+)\.json", request.url.path)
        assert found and request.url.host == HOSTS[found[1]]
        table, soql = found[1], request.url.params["$query"]
        # A whole portal can fail, one table, or one kind of read, such as the full rows of a table.
        for broken, reply in self.broken.items():
            if broken in f"{request.url.host} {table} {soql}":
                return reply
        assert " limit " in soql or "count(" in soql or "group by cityzip" in soql
        source = f'"{table}"'
        if search := re.search(r" search ('(?:[^']|'')*')", soql):
            soql = soql.replace(search[0], "")
            words = "||' '||".join(f"coalesce({column},'')" for column in COLUMNS[table])
            source = f"(select rowid,* from {source} where hit({words},{search[1]}))"
        head, *rest = re.split(r" (?=where |order by |group by |limit )", soql, maxsplit=1)
        sql = f"{head} from {source} {rest[0] if rest else ''}".replace(":id", "rowid")
        # The portals put blank cells first in descending order, unless the query says null last.
        sql = re.sub(r"\bdesc\b(?! null)", "desc nulls first", sql).replace(
            "null last", "nulls last"
        )
        cursor = self.db.execute(sql)
        names = [column[0] for column in cursor.description]
        rows = [
            {
                name: json.loads(value) if name == "business_details" else str(value)
                for name, value in zip(names, row, strict=True)
                if value is not None and name != "rowid"
            }
            for row in cursor.fetchall()
        ]
        headers = {"last-modified": "Thu, 24 Dec 2026 20:44:37 GMT"}
        return httpx.Response(200, json=rows, headers=headers)


@pytest.fixture
def portal(monkeypatch: pytest.MonkeyPatch) -> Portal:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(module, "datetime", Clock)
    return Portal()


async def ask(handler: Any, capability: str, **options: Any) -> Any:
    if capability != GET:
        # Texas and Iowa have tests of their own in test_state_company_files.
        options.setdefault("state", ["NY", "OR", "CO"])
    settings = Settings(
        _env_file=None,
        min_host_interval_seconds=0,
        socrata_app_token=options.pop("token", None),
    )
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


async def ids(portal: Portal, **options: Any) -> list[str]:
    result = await ask(portal, SEARCH, **options)
    return [row["business_id"] for row in result.data["companies"]]


async def one(portal: Portal, state: str, number: int, **options: Any) -> dict[str, Any]:
    result = await ask(portal, GET, state=state, business_id=str(number), **options)
    return result.data["company"]


# Search


async def test_newest_companies_of_every_state_come_first(portal):
    result = await ask(portal, SEARCH, limit=3)
    rows = result.data["companies"]
    assert [row["business_id"] for row in rows] == ["401", "101", "304"]
    assert (result.data["count"], result.data["total"]) == (3, 9)
    assert (result.page.total, result.page.next_cursor) == (9, "3")
    assert result.data["not_searched"] == {}
    assert [*result.data["missing_by_state"]] == ["NY", "OR", "CO"]
    assert "Trade names are left out" in result.data["note"]
    assert result.data["tables_updated"]["data.ny.gov/n9v6-gdp6"] == "2026-12-24"
    assert "https://data.ny.gov/d/n9v6-gdp6" in result.source_urls
    item = result.primitives[1]
    assert (item.id, item.name) == ("state-company-registers:NY:101", "OAK STREET BAKERY LLC")
    assert item.identifiers == {"ny_business_id": "101"}
    # The start of a company is no publication date. The table was last changed on Dec 24.
    assert item.published_at is None and item.attributes["registered"] == "2026-12-01"
    assert item.updated_at.date().isoformat() == "2026-12-24"
    assert item.headquarters is None and item.location == "1 Example Ave, Brooklyn, NY, 11201"
    assert "Registered 2026-12-01" in item.summary


async def test_pages_join_without_a_gap(portal):
    everything = await ids(portal, limit=100)
    pages = [await ids(portal, limit=2, offset=offset) for offset in range(0, 10, 2)]
    assert [number for page in pages for number in page] == everything
    last = await ask(portal, SEARCH, limit=5, offset=5)
    assert last.page.next_cursor is None
    past = await ask(portal, SEARCH, offset=50)
    assert "offset is past the last match" in past.data["note"]


@pytest.mark.parametrize("state", ["NY", "OR", "CO", ["NY", "OR", "CO"]])
async def test_x6_companies_without_a_day_do_not_break_the_pages(portal, state):
    portal.add("n9v6-gdp6", *(ny(n, f"UNDATED {n} LLC", "2020-01-01") for n in range(180, 184)))
    portal.add("tckn-sxa6", *(oregon(n, f"BLANK {n} LLC", "", OFFICE) for n in range(380, 384)))
    portal.add("4ykn-tg5h", *(co(n, f"Dateless {n} LLC", "2020-01-01") for n in range(480, 484)))
    for table, column, first in (
        ("n9v6-gdp6", "initial_dos_filing_date", 180),
        ("tckn-sxa6", "registry_date", 380),
        ("4ykn-tg5h", "entityformdate", 480),
    ):
        key = module._TABLES[{180: "NY", 380: "OR", 480: "CO"}[first]][0].key
        portal.db.execute(f'update "{table}" set {column} = null where {key} >= "{first}"')
    whole = await ask(portal, SEARCH, state=state, limit=100)
    total = whole.data["total"]
    pages = [await ids(portal, state=state, limit=3, offset=at) for at in range(0, total, 3)]
    found = [number for page in pages for number in page]
    assert len(found) == len({*found}) == total
    assert found == [row["business_id"] for row in whole.data["companies"]]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "NY"}, ["101", "103", "104", "102"]),
        ({"state": "Oregon"}, ["304", "301", "303"]),
        ({"state": ["CO", "new york"], "registered_from": "2026-12-01"}, ["401", "101"]),
        ({"registered_from": "2026-11-01", "registered_to": "2026-11-10"}, ["304", "301", "103"]),
        ({"city": "brooklyn"}, ["101"]),
        ({"city": "Portland, OR"}, ["301"]),
        ({"city": "Fort Collins"}, ["401"]),
        ({"city": "Saint Regis Falls"}, ["104"]),
        ({"city": "NYC"}, ["103", "102"]),
        ({"city": "Albany"}, []),
        ({"zip_code": "10118"}, ["103", "102"]),
        ({"zip_code": "97205"}, ["301"]),
        ({"county": "Kings County"}, ["101"]),
        ({"county": "Brooklyn"}, ["101"]),
        ({"county": "manhattan"}, ["103", "102"]),
        ({"county": "St Lawrence"}, ["104"]),
        ({"county": "Saint Lawrence County"}, ["104"]),
        ({"county": "County of St. Lawrence, NY"}, ["104"]),
        ({"county": "The Kings"}, ["101"]),
        ({"city": "The Brooklyn"}, ["101"]),
        ({"county": "Multnomah"}, ["301"]),
        ({"county": "Multnomah", "business_type": "trade_name"}, ["302"]),
        ({"business_type": "llc"}, ["401", "101", "301", "404"]),
        ({"business_type": "corporation"}, ["304", "103", "102"]),
        ({"business_type": "nonprofit"}, ["104", "303"]),
        ({"business_type": "trade_name", "state": "CO"}, ["501", "502"]),
        ({"business_type": ["trade_name", "nonprofit"]}, ["501", "502", "302", "104", "303"]),
        ({"formed_in": "elsewhere"}, ["304", "103"]),
        ({"formed_in": "same_state", "state": "NY"}, ["101", "104", "102"]),
        ({"status": "delinquent"}, ["402"]),
        ({"status": "closed", "state": "CO"}, ["403"]),
        ({"status": "any", "state": "CO"}, ["401", "404", "405", "402", "403"]),
        ({"zip_code": "80202", "status": "any"}, ["402", "403"]),
        ({"street": "350 Fifth Ave"}, ["103", "102"]),
        ({"street": "350 5th Avenue", "zip_code": "10118"}, ["103", "102"]),
        ({"street": "5 Peak Drive"}, ["501", "401"]),
        ({"street": "5 Peak Drive", "status": "any", "city": "Denver"}, ["402"]),
        ({"street": "7 Pine Street"}, ["304", "301", "302"]),
        ({"street": "87-50 69th Avenue"}, ["104"]),
        ({"street": "50 69th Avenue"}, ["104"]),
        ({"street": "35 Fifth Ave"}, []),
        ({"street": "350 Fifth Avenue, New York, NY 10118"}, ["103", "102"]),
    ],
)
async def test_filters(portal, options, expected):
    assert await ids(portal, **options) == expected


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("obrien and sons", ["102"]),
        ("O BRIEN SONS", ["102"]),
        ("O'Brien & Sons Inc", ["102"]),
        ("aspen tile", ["401", "501"]),
        ("tile aspen", ["501", "401"]),
        ("oak street", ["101", "302"]),
        ("oak st bakery", []),
        ("janes pies", ["502"]),
        ("baker", ["101"]),
        ("ken", []),
    ],
)
async def test_names_match_however_they_are_spelled(portal, typed, expected):
    assert await ids(portal, name=typed) == expected


async def test_a_name_only_needs_its_own_letters(portal):
    portal.add("n9v6-gdp6", ny(110, "SAINT MARK DELI", "2020-01-01"))
    assert await ids(portal, name="St. Mark") == ["110"]


async def test_former_names_are_shown_and_obey_the_filters(portal):
    result = await ask(portal, SEARCH, name="cedar lending", state="NY")
    assert [row["business_id"] for row in result.data["companies"]] == ["103"]
    assert result.data["companies"][0]["other_name_that_fits"] == "CEDAR LENDING CORP."
    assert result.data["total"] == 1
    assert await ids(portal, name="cedar lending", county="Kings") == []
    rows = (await ask(portal, SEARCH, name="aspen first")).data["companies"]
    assert [(r["name"], r["other_name_that_fits"]) for r in rows] == [
        ("Later Name LLC", "Aspen First LLC")
    ]
    current = (await ask(portal, SEARCH, name="pine funding")).data["companies"]
    assert "other_name_that_fits" not in current[0]


async def test_a_current_name_comes_before_a_former_one(portal):
    portal.add("n9v6-gdp6", ny(113, "CEDAR LENDING CORP.", "1990-01-01"))
    assert await ids(portal, name="cedar lending", state="NY") == ["113", "103"]


async def test_a_closed_company_with_one_name_shows_no_other_name(portal):
    rows = (await ask(portal, SEARCH, name="birch", state="NY", status="closed")).data["companies"]
    assert [row.get("other_name_that_fits") for row in rows] == [None, "BIRCH CAFE, INC."]


async def test_a_colorado_nonprofit_is_no_corporation(portal):
    portal.add("4ykn-tg5h", co(406, "Peak Helpers", "2017-01-01", entitytype="DNC"))
    corporations = await ids(portal, state="CO", business_type="corporation", status="any")
    assert corporations == ["402", "403"]
    assert await ids(portal, state="CO", business_type="nonprofit") == ["406"]


async def test_a_street_needs_its_whole_house_number(portal):
    portal.add(
        "4ykn-tg5h",
        co(
            407,
            "Pines LLC",
            "2017-01-01",
            **co_place("principal", "15 Peak Dr", "Unit 5", "Denver", "CO", "80202"),
        ),
    )
    assert "407" not in await ids(portal, street="5 Peak Dr", state="CO")
    await ids(portal, street="350 5th Ave", state="NY")
    asked = [soql.split(" search ")[1] for soql in portal.asked("n9v6-gdp6") if "search" in soql]
    assert [one.split(" limit")[0] for one in asked] == ["'350 5TH'", "'350 FIFTH'"]


async def test_a_trade_name_filing_is_no_former_name(portal):
    assert await ids(portal, name="aspen brand") == []


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"status": "closed"}, ["202", "201"]),
        ({"status": "any"}, ["202", "201"]),
        ({"status": "active"}, ["202", "201"]),
        ({"status": "closed", "business_type": "llc"}, ["202"]),
        ({"status": "closed", "business_type": "nonprofit"}, []),
        ({"status": "closed", "formed_in": "elsewhere"}, ["202"]),
        ({"status": "closed", "formed_in": "same_state"}, ["201"]),
        ({"status": "closed", "registered_from": "1990-01-01"}, ["202"]),
        ({"status": "closed", "registered_to": "1989-12-31"}, ["201"]),
        ({"status": "closed", "city": "Buffalo"}, ["201"]),
        ({"status": "closed", "zip_code": "14202"}, ["201"]),
        ({"status": "closed", "zip_code": "14203"}, []),
        ({"status": "closed", "county": "Erie"}, ["201"]),
        ({"status": "closed", "street": "6 Lake Street"}, ["201"]),
        ({"status": "closed", "street": "7 Lake Street"}, []),
    ],
)
async def test_closed_new_york_companies_are_found_by_name(portal, options, expected):
    assert await ids(portal, name="birch", state="NY", **options) == expected


async def test_any_status_marks_open_and_closed(portal):
    portal.add("n9v6-gdp6", ny(111, "BIRCH ROOFING LLC", "2021-01-01"))
    portal.add("63wc-4exh", paper(111, "q", "2021-01-01", "ARTICLES", "BIRCH ROOFING LLC"))
    rows = (await ask(portal, SEARCH, name="birch", state="NY", status="any")).data["companies"]
    assert {row["business_id"]: row["status"] for row in rows} == {
        "111": "Active",
        "202": "Inactive",
        "201": "Inactive",
    }
    assert await ids(portal, name="birch", state="NY", status="closed") == ["202", "201"]


async def test_an_ended_company_does_not_look_missing(portal):
    """A search for active companies by name shows the others when no active one has the name."""
    result = await ask(portal, SEARCH, name="Aspen Rentals")
    (row,) = result.data["companies"]
    assert (row["business_id"], row["status"]) == ("402", "Delinquent")
    assert "No active company fits this name" in result.data["note"]
    assert "active businesses only" in result.data["not_searched"]["OR"]
    # Active companies with other names stay, and only the exact name is added.
    portal.add("4ykn-tg5h", co(406, "Aspen Rentals of Ohio LLC", "2020-01-01"))
    portal.add("4ykn-tg5h", co(407, "Aspen Rentals of Utah LLC", "2020-01-01", "Withdrawn"))
    assert await ids(portal, name="Aspen Rentals") == ["402", "406"]
    both = await ask(portal, SEARCH, name="Aspen Rentals", limit=1, offset=1)
    assert (both.data["companies"][0]["business_id"], both.data["total"]) == ("406", 2)
    # An active company with the name is enough.
    portal.add("4ykn-tg5h", co(408, "Aspen Rentals LLC", "2021-01-01"))
    found = await ask(portal, SEARCH, name="Aspen Rentals")
    assert [row["business_id"] for row in found.data["companies"]] == ["408", "406"]
    assert "No active company" not in found.data["note"]


async def test_closed_companies_do_not_push_out_an_active_one(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_ROWS", 2)
    portal.add("4ykn-tg5h", co(406, "Aspen Rentals LLC", "2001-01-01"))
    for number in range(410, 415):
        portal.add("4ykn-tg5h", co(number, "Aspen Rentals LLC", "2024-01-01", "Withdrawn"))
    found = await ask(portal, SEARCH, name="Aspen Rentals", state="CO")
    assert [row["business_id"] for row in found.data["companies"]] == ["406"]


async def test_closed_companies_that_were_not_read_are_named(portal, monkeypatch):
    read = module._Portals.companies

    async def breaks(self: Any, table: Any, options: Any) -> Any:
        if options.status == "any" and table.state == "NY":
            raise UpstreamError("The portal is down")
        return await read(self, table, options)

    monkeypatch.setattr(module._Portals, "companies", breaks)
    result = await ask(portal, SEARCH, name="birch", state=["NY", "CO"])
    assert "Closed companies in New York were not read" in str(result.data["not_searched"]["NY"])


PA_COLUMNS = (
    "business_name_source_ business_name filing_number address_line1 address_line2 city state zip "
    "typeofbusinessregistration creationdate party_type last_name middle_name first_name "
    "shortcountyname county_code"
).split()


def penn(number: int, name: str, filed: str, **over: Any) -> dict[str, Any]:
    return {
        "filing_number": f"{number:010}",
        "business_name_source_": name,
        "creationdate": day(filed),
        "typeofbusinessregistration": "Domestic Limited Liability Company",
        "shortcountyname": "Erie",
        "address_line1": "4 Lake Rd",
        "city": "Erie",
        "state": "PA",
        "zip": "16501-0",
        **over,
    }


async def test_pennsylvania_joins_the_rows_of_a_business(monkeypatch):
    monkeypatch.setitem(COLUMNS, "xvd7-5r2c", PA_COLUMNS)
    monkeypatch.setitem(HOSTS, "xvd7-5r2c", "data.pa.gov")
    monkeypatch.setattr(module, "datetime", Clock)
    portal = Portal()
    portal.add(
        "xvd7-5r2c",
        penn(71, "Larch Heating, LLC", "2024-05-06", party_type="Governor", **person("Jo", "Doe")),
        penn(71, "Larch Heating, LLC", "2024-05-06", party_type="President", **person("Al", "Roe")),
        penn(
            72,
            "LARCH TOOLS INC",
            "1753-01-01",
            city="York",
            shortcountyname="York",
            typeofbusinessregistration="Domestic Business Corporation",
        ),
        penn(73, "Larchmont Heating LLC", "2026-01-02", party_type="Organizer"),
    )

    async def found(**options: Any) -> list[str]:
        return [str(int(number)) for number in await ids(portal, state="Pennsylvania", **options)]

    assert await found(name="Larch Heating") == ["71"]
    assert all(" search " in query for query in portal.asked("xvd7-5r2c")[:1])
    assert await found(city="Erie") == ["73", "71"]
    assert await found(county="York County", business_type="llc") == []
    assert await found(street="4 Lake Road", registered_from="2024-01-01") == ["73", "71"]
    assert await found(registered_to="2025-01-01") == ["71"]  # No date is no early date.
    whole = await ask(portal, GET, state="PA", business_id="71")
    company = whole.data["company"]
    assert [one["designation"] for one in company["principals"]] == ["Governor", "President"]
    assert company["address"] == "4 Lake Rd, Erie, PA, 16501"
    assert "no longer operate" in company["status_label"]
    people = await ask(portal, PEOPLE, state="PA", name="jo doe")
    assert [row["designation"] for row in people.data["people"]] == ["Governor"]
    closed = await ask(portal, SEARCH, state="PA", status="closed", name="larch")
    assert "registered businesses only" in closed.data["not_searched"]["PA"]


@pytest.mark.parametrize(
    ("options", "state", "reason"),
    [
        ({"county": "Kings"}, "CO", "publishes no county"),
        ({"status": "delinquent"}, "NY", "Only Colorado"),
        ({"status": "delinquent"}, "OR", "Only Colorado"),
        ({"status": "closed"}, "OR", "active businesses only"),
        ({"status": "any"}, "OR", "active businesses only"),
        ({"status": "closed"}, "NY", "only by name"),
        ({"status": "any"}, "NY", "only by name"),
        ({"business_type": "trade_name"}, "NY", "without the company behind them"),
        ({"business_type": "trade_name", "formed_in": "elsewhere"}, "CO", "no home state"),
    ],
)
async def test_a_state_that_cannot_answer_says_why(portal, options, state, reason):
    result = await ask(portal, SEARCH, **options)
    assert reason in result.data["not_searched"][state]


async def test_an_empty_answer_says_why(portal):
    result = await ask(portal, SEARCH, name="zebra wagons")
    assert (result.data["companies"], result.data["total"]) == ([], 0)
    assert "No company fits this search. Try fewer words" in result.data["note"]
    assert "Closed and delinquent companies were searched too" in result.data["note"]
    county = await ask(portal, SEARCH, county="Exampleton")
    assert "Check the spelling of the county" in county.data["note"]
    nothing = await ask(portal, SEARCH, state="OR", status="closed")
    assert nothing.data["total"] is None
    assert "No register can answer this" in nothing.data["note"]
    assert portal.asked("tckn-sxa6") and nothing.source_urls == []


async def test_the_row_ceiling_is_reported(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    result = await ask(portal, SEARCH, name="oak street", state=["NY", "OR"])
    assert result.data["total"] == 2
    portal.add("n9v6-gdp6", ny(112, "OAK STREET BOOKS LLC", "2021-01-01"))
    result = await ask(portal, SEARCH, name="oak street", state="NY")
    assert result.data["total"] is None and result.page.total is None
    assert "More than 1 New York rows fit" in result.data["note"]


async def test_a_common_word_in_the_filings_is_reported(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_FILINGS", 1)
    result = await ask(portal, SEARCH, name="birch", state="NY", status="closed")
    assert result.data["total"] is None
    assert "Too many New York filings hold these words" in result.data["note"]


async def test_slow_filings_do_not_hold_up_the_answer(portal, monkeypatch):
    monkeypatch.setattr(module, "_FILINGS_SECONDS", 0.0)
    result = await ask(portal, SEARCH, name="oak street", state="NY")
    assert [row["business_id"] for row in result.data["companies"]] == ["101"]
    assert result.data["total"] is None
    assert "some former names were not checked" in result.data["note"]


async def test_too_many_former_names_are_reported(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_OLD_NAMES", 1)
    result = await ask(portal, SEARCH, name="birch", state="NY", status="closed")
    assert [row["business_id"] for row in result.data["companies"]] == ["202"]
    assert result.data["total"] is None
    assert "2 more New York companies" in result.data["note"]


async def test_paging_has_an_end(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_OFFSET", 1)
    result = await ask(portal, SEARCH, limit=2)
    assert result.page.next_cursor is None
    assert "Paging stops after 1 rows" in result.data["note"]


async def test_the_nearest_name_wins_where_a_company_has_two(portal):
    portal.add("n9v6-gdp6", ny(130, "MAPLE L.L.C.", "2020-01-01"), fictitious(131))
    portal.add("63wc-4exh", *fictitious_papers(131))
    rows = (await ask(portal, SEARCH, name="Maple Inc", state="NY")).data["companies"]
    assert [(r["business_id"], r.get("other_name_that_fits")) for r in rows] == [
        ("131", "MAPLE INC."),
        ("130", None),
    ]
    assert (rows[0]["name"], rows[0]["legal_name"]) == ("MAPLE COMPUTER", "MAPLE INC.")


async def test_a_name_search_reads_the_office_from_old_statements(portal):
    law = place("dos_process", "2 Law Way", "-", "Albany", "NY", "12207")
    portal.add(
        "n9v6-gdp6",
        ny(140, "CEDAR SECURITIES INC", "2001-01-01", **law),
        ny(141, "CEDAR SECURITIES TWO INC", "2002-01-01", **law),
        ny(142, "LATER CEDAR INC", "2003-01-01", **law),
    )
    portal.add("63wc-4exh", paper(142, "m1", "2003-01-01", "FORMED", "CEDAR SECURITIES INC."))
    troy = ("4", "", "3 River St", "-", "TROY", "NY", "12180")
    portal.add(
        "2tms-hftb",
        ny_place(140, "k1", "2015-01-01", *troy),
        ny_place(141, "k2", "2010-01-01", *troy),
        ny_place(141, "k3", "2015-01-01", "4", "", "4 Lake St", "-", "BUFFALO", "NY", "14202"),
        ny_place(142, "k4", "2015-01-01", *troy),
    )
    search = {"name": "cedar securities", "state": "NY"}
    for spot in ({"city": "Troy"}, {"zip_code": "12180"}, {"city": "Troy", "zip_code": "12180"}):
        assert await ids(portal, **search, **spot) == ["140", "142"]
    assert await ids(portal, **search, city="Troy", zip_code="14202") == []
    result = await ask(portal, SEARCH, **search, city="Troy")
    row = result.data["companies"][0]
    assert (row["city"], row["address_reported"]) == ("TROY", "2015-01-01")
    assert "place_label" not in row
    assert result.data["total"] == 2
    # The address for legal papers still fits, and the row says that the office is elsewhere.
    mail = (await ask(portal, SEARCH, **search, city="Albany")).data["companies"]
    assert [row["business_id"] for row in mail] == ["140", "142", "141"]
    assert all(row["place_label"] == module._OFFICE_ELSEWHERE for row in mail)
    plain = await ask(portal, SEARCH, state="NY", city="Albany")
    assert {row["business_id"]: "place_label" in row for row in plain.data["companies"]} == {
        "140": True,
        "141": True,
        "142": True,
    }
    assert "Older companies whose office is here" in plain.data["note"]


async def test_unread_offices_are_reported(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_OFFICES", 1)
    result = await ask(portal, SEARCH, name="oak street", city="Troy", state="NY")
    assert "Only the offices of" not in result.data["note"]
    portal.add("n9v6-gdp6", *(ny(n, f"OAK STREET {n} LLC", "2001-01-01") for n in (150, 151)))
    result = await ask(portal, SEARCH, name="oak street", city="Troy", state="NY")
    assert result.data["total"] is None
    assert "Only the offices of 1 were read" in result.data["note"]


@pytest.mark.parametrize(
    "typed", ["1 Sample Plaza Center", "One Sample Plaza Center", "ONE SAMPLE PLZ CTR"]
)
async def test_a_spelled_house_number_is_the_same_building(portal, typed):
    for number, street in ((410, "ONE SAMPLE PLAZA CENTRE"), (411, "1 Sample Plz Ctr, Fl 9")):
        portal.add("4ykn-tg5h", co(number, "Tower LLC", "2020-01-01", principaladdress1=street))
    portal.add("4ykn-tg5h", co(412, "Tower LLC", "2020-01-01", principaladdress1="11 Sample Plaza"))
    assert await ids(portal, street=typed) == ["411", "410"]


async def test_a_direction_matters_only_when_it_was_typed(portal):
    streets = {420: "5 S Elm Ave", 421: "5 SW Elm Avenue", 422: "5 Elm Ave", 423: "5 Old Elm Ave"}
    for number, street in streets.items():
        portal.add("4ykn-tg5h", co(number, "Elm LLC", "2020-01-01", principaladdress1=street))
    result = await ask(portal, SEARCH, street="5 Elm Ave")
    assert [row["business_id"] for row in result.data["companies"]] == ["422", "421", "420"]
    assert "with N, S, E or W before the street name are included" in result.data["note"]
    result = await ask(portal, SEARCH, street="5 SW Elm Ave, Denver")
    assert [row["business_id"] for row in result.data["companies"]] == ["421"]
    assert "The street searched was 5 SW Elm Ave." in result.data["note"]
    assert "are included" not in result.data["note"]


async def test_a_trade_name_goes_by_the_status_of_its_owner(portal):
    brand = {"tradenamedescription": "Closed Pies", "dateadded": day("2020-01-01")}
    portal.add(
        "u7sb-g482",
        {"mastertradenameid": "510", "entitystatus": "VDISS", **brand},
        {"mastertradenameid": "511", "entitystatus": "DQQ", **brand},
        {"mastertradenameid": "512", "entitystatus": "RP_NC", **brand},
    )
    pies = {"name": "closed pies", "state": "CO"}
    assert await ids(portal, **pies) == ["512"]
    assert await ids(portal, **pies, status="delinquent") == ["511"]
    assert await ids(portal, **pies, status="closed") == ["510"]
    rows = (await ask(portal, SEARCH, **pies, status="any")).data["companies"]
    assert [row["owner_status"] for row in rows] == [
        "Noncompliant",
        "Delinquent",
        "Voluntarily Dissolved",
    ]
    kind = {"state": "CO", "business_type": "trade_name"}
    assert await ids(portal, **kind, status="closed") == ["510"]


async def test_the_dalles_keeps_its_article(portal):
    portal.add(
        "tckn-sxa6",
        oregon(310, "DAM TOURS LLC", "2020-01-01", OFFICE, **spot("1 A St", "THE DALLES", "97058")),
    )
    assert await ids(portal, city="The Dalles") == await ids(portal, city="Dalles, OR") == ["310"]


# Records


def fictitious(number: int) -> dict[str, Any]:
    kind = "FOREIGN BUSINESS CORPORATION"
    return ny(number, "MAPLE COMPUTER", "1985-07-02", entity_type=kind, jurisdiction="CALIFORNIA")


def fictitious_papers(number: int) -> list[dict[str, Any]]:
    used = {"fict_name": "MAPLE COMPUTER"}
    return [
        paper(number, "f1", "1985-07-02", "APPLICATION OF AUTHORITY", "MAPLE TOYS, INC.", **used),
        paper(number, "f2", "2025-07-23", BIENNIAL, "MAPLE INC.", **used),
    ]


async def test_a_fictitious_name_is_not_the_legal_name(portal):
    portal.add("n9v6-gdp6", fictitious(131))
    portal.add("63wc-4exh", *fictitious_papers(131), *fictitious_papers(203))
    result = await ask(portal, GET, state="NY", business_id="131")
    row = result.data["company"]
    assert (row["name"], row["legal_name"]) == ("MAPLE COMPUTER", "MAPLE INC.")
    assert row["former_names"] == ["MAPLE TOYS, INC."]
    assert row["filings"][0]["fictitious_name"] == "MAPLE COMPUTER"
    assert result.primitives[0].legal_name == "MAPLE INC."
    closed = await one(portal, "NY", 203)
    assert (closed["name"], closed["legal_name"]) == ("MAPLE COMPUTER", "MAPLE INC.")
    assert await ids(portal, name="maple computer", state="NY", status="closed") == ["203"]
    assert "legal_name" not in await one(portal, "NY", 103)


async def test_the_chief_executive_of_the_register_comes_first(portal):
    filed = ("n1", "2025-01-01", "3")
    portal.add(
        "n9v6-gdp6",
        ny(135, "THREE CHIEFS INC", "2001-01-01", chairman_name="PAT B. SAMPLE"),
        ny(136, "NEW CHIEF INC", "2001-01-01", chairman_name="PAT SAMPLE"),
    )
    portal.add(
        "2tms-hftb",
        ny_place(135, *filed, "ROB EXAMPLE", "1 A St"),
        ny_place(135, *filed, "PAT SAMPLE", "2 B St"),
        ny_place(135, *filed, "KIM EXAMPLE", "3 C St"),
        ny_place(136, *filed, "ROB EXAMPLE", "1 A St"),
    )
    chiefs = (await one(portal, "NY", 135))["principals"]
    assert [(c["name"], c["address"], c.get("role_label")) for c in chiefs] == [
        ("PAT SAMPLE", "2 B St", None),
        ("ROB EXAMPLE", "1 A St", module._ALSO_NAMED),
        ("KIM EXAMPLE", "3 C St", module._ALSO_NAMED),
    ]
    newer = (await one(portal, "NY", 136))["principals"]
    assert [c["name"] for c in newer] == ["PAT SAMPLE", "ROB EXAMPLE"]
    found = (await ask(portal, PEOPLE, name="kim example", state="NY")).data["people"]
    assert [row["role_label"] for row in found] == [module._ALSO_NAMED]


async def test_a_foreign_address_names_its_country(portal):
    paris = ("9 Rue Exemple", "-", "PARIS", "-", "75001", "FR")
    names = ("address1", "address2", "city", "state", "zipcode", "country")
    block = {f"principal{n}": v for n, v in zip(names, paris, strict=True) if v != "-"}
    home = {"mailingcity": "Denver", "mailingstate": "CO", "mailingcountry": "CO"}
    portal.add("4ykn-tg5h", co(430, "Exemple LLC", "2020-01-01", **block, **home))
    row = await one(portal, "CO", 430)
    assert (row["address"], row["country"]) == ("9 Rue Exemple, PARIS, 75001, France", "France")
    assert row["mailing_address"] == "Denver, CO"
    london = ny_place(102, "d9", "2026-01-01", "3", "LEE EXAMPLE", "5 Sample St", "-", "LONDON")
    portal.add("2tms-hftb", {**london, "country": "GBR"})
    (found,) = (await ask(portal, PEOPLE, name="lee example", state="NY")).data["people"]
    assert found["address"] == "5 Sample St, LONDON, United Kingdom"
    assert "country" not in await one(portal, "CO", 401)


async def test_a_company_that_merged_in_is_no_former_name(portal):
    portal.add(
        "casm-dbbj",
        *(
            {
                "entityid": "404",
                "transactionid": f"x{line}",
                "historydes": document,
                "receiveddate": day("2024-01-17"),
                "name": name,
            }
            for line, (document, name) in enumerate(
                (
                    ("Statement of Merger", "Swallowed Inc."),
                    ("Statement of Merger", "Later Name LLC"),
                    ("Renew Name Reservation", "Reserved Inc."),
                    ("Statement of Trademark Registration of a Reporting Entity", "Marked Inc."),
                )
            )
        ),
    )
    row = await one(portal, "CO", 404)
    assert row["former_names"] == ["Aspen First LLC"]
    assert [(m["name"], m["filed"]) for m in row["merged_companies"]] == [
        ("Swallowed Inc.", "2024-01-17")
    ]
    for name in ("swallowed", "reserved", "marked"):
        assert await ids(portal, name=name, state="CO") == []


@pytest.mark.parametrize("day", [None, "", "not on file"])
async def test_x5_one_oregon_business_without_a_day_does_not_stop_the_answer(portal, day):
    portal.add("tckn-sxa6", oregon(330, "DAYLESS LLC", "", OFFICE) | {"registry_date": day})
    result = await ask(portal, SEARCH, name="dayless", state=["NY", "OR", "CO"])
    [row] = result.data["companies"]
    assert (row["business_id"], row["status"]) == ("330", "Active")
    assert "principals_label" not in row and not result.partial
    company = await one(portal, "OR", 330)
    assert company["name"] == "DAYLESS LLC" and company.get("registered") == (day or None)


async def test_x7_the_day_of_a_table_is_not_said_to_be_the_day_of_a_row(portal):
    """The state loads the whole table every day, also when a row is years old."""
    search = await ask(portal, SEARCH, name="oak street bakery", state="NY")
    record = await ask(portal, GET, state="NY", business_id="101")
    for result in (search, record):
        assert result.primitives[0].updated_at.date().isoformat() == "2026-12-24"
        assert "changed the whole table, not the day of its row" in result.data["note"]
    nothing = await ask(portal, SEARCH, name="nobody has this name", state="NY")
    assert "updated_at" not in nothing.data["note"]
    for capability, options in (
        (SEARCH, {"state": "NY", "name": "oak street bakery"}),
        (GET, {"state": "NY", "business_id": "101"}),
    ):
        _, short, _ = await through_the_gateway(portal, capability, **options)
        assert "changed the whole table" in str(short.sources[0].limitations)


async def test_a_new_oregon_business_waits_for_its_owners(portal):
    portal.add(
        "tckn-sxa6",
        oregon(320, "BRAND NEW LLC", "2026-12-02", OFFICE),
        oregon(321, "OLDER LLC", "2024-12-02", OFFICE),
        oregon(322, "LISTED LLC", "2026-10-02", OFFICE),
    )
    portal.add("9vys-vbud", oregon(322, "LISTED LLC", "2026-10-02", AGENT))
    result = await ask(portal, GET, state="OR", business_id="320")
    assert result.data["company"]["principals_label"] == module._NO_OWNERS_YET
    assert result.data["note"].startswith(module._NO_OWNERS_YET)
    assert "a month can be missing" in result.data["missing_by_state"]["OR"]
    for number in (321, 322):
        other = await ask(portal, GET, state="OR", business_id=str(number))
        assert "principals_label" not in other.data["company"]
        assert "names no officer or owner here" in other.data["note"]


async def test_a_new_york_company(portal):
    row = await one(portal, "NY", 102)
    assert row["name"] == "O'BRIEN & SONS, INC."
    assert (row["status"], row["registered"]) == ("Active", "1999-01-05")
    assert (row["county"], row["formation_place"]) == ("New York", "New York")
    assert row["address"] == "350 FIFTH AVENUE, FL 2, NEW YORK, NY, 10118"
    assert row["address_label"].startswith("A person named here gives the same address")
    assert (row["city"], row["state"], row["zip_code"]) == ("NEW YORK", "NY", "10118")
    assert (row["office_name"], row["mailing_address"]) == (
        "O'BRIEN STORE",
        "2 Law Way, Albany, NY, 12207",
    )
    assert row["mailing_address_label"].startswith("New York sends legal papers")
    assert row["principals"] == [
        {
            "name": "PAT SAMPLE",
            "party_type": "person",
            "designation": "CHIEF EXECUTIVE OFFICER",
            "address": "350 Fifth Ave, Fl 2, NEW YORK, NY, 10118",
            "address_label": "This party is a person. The address may be a home.",
            "last_reported": "2025-01-01",
        }
    ]
    assert row["agents"] == [
        {
            "name": "SAMPLE AGENTS INC",
            "party_type": "organization",
            "address": "9 STATE ST, ALBANY, NY, 12207",
        }
    ]
    assert row["authorized_stock"] == [{"shares": 5000, "type": "PAR VALUE", "par_value": 0.01}]
    assert row["record_url"] == "https://data.ny.gov/resource/n9v6-gdp6.json?dos_id=102"


async def test_assumed_names_never_reach_a_new_york_company(portal):
    assert "BIRCH MARKET" not in json.dumps(await one(portal, "NY", 102))
    closed = await one(portal, "NY", 201)
    assert "SUNNY MART" not in json.dumps(closed)
    assert await ids(portal, name="sunny mart", state="NY", status="any") == []
    fresh = await one(portal, "NY", 101)
    assert fresh["newest_filing"] == {
        "document": "ARTICLES OF ORGANIZATION",
        "filed": "2026-12-01",
        "filed_by": "SAMPLE FILING CO",
        "filer_address": "8 Desk Rd, ALBANY, NY, 12207",
        "filer_label": module._FILER,
    }
    with pytest.raises(ResourceNotFound):
        await one(portal, "NY", 299)


async def test_the_chief_executive_without_a_street(portal):
    portal.add(
        "n9v6-gdp6",
        ny(
            120,
            "ELM INC",
            "2020-01-01",
            chairman_name="PAT SAMPLE",
            **place("chairman", "PAT SAMPLE", "-", "TROY", "NY", "121801234"),
        ),
    )
    (chief,) = (await one(portal, "NY", 120))["principals"]
    assert chief["address"] == "TROY, NY, 12180-1234"


async def test_a_mailing_name_loses_its_care_of(portal):
    row = await one(portal, "NY", 101)
    assert row["mailing_name"] == "JANE SAMPLE"
    assert (row["city"], row["zip_code"]) == ("Brooklyn", "11201")
    assert "address" not in row


async def test_a_closed_new_york_company_comes_from_its_filings(portal):
    result = await ask(portal, GET, state="NY", business_id="201", filing_limit=1)
    row = result.data["company"]
    assert (row["name"], row["status"], row["status_since"]) == (
        "BIRCH DINER, INC.",
        "Inactive",
        "2009-01-02",
    )
    assert (row["registered"], row["county"]) == ("1980-03-04", "Erie")
    assert (row["address"], row["zip_code"]) == ("6 Lake St, BUFFALO, NY, 14202", "14202")
    assert (row["mailing_name"], row["formation_place"]) == ("THE CORPORATION", "New York")
    assert [p["name"] for p in row["principals"]] == ["JANE SAMPLE"]
    assert [p["name"] for p in row["agents"]] == ["HART & SAMPLE LLP"]
    assert row["former_names"] == ["BIRCH CAFE, INC."]
    assert row["filing_count"] == 2
    assert row["filings"] == [
        {
            "filing_number": "b3",
            "document": "CERTIFICATE OF DISSOLUTION",
            "filed": "2010-05-06",
            "effective": "2010-05-07",
            "name": "BIRCH DINER, INC.",
            "law": "BCL 1003",
            "formed_where_it_comes_from": "1979-03-04",
        }
    ]
    assert "Only the newest filings are shown" in result.data["note"]
    assert row["record_url"] == "https://data.ny.gov/resource/63wc-4exh.json?corpid_num=201"
    assert (await one(portal, "NY", 202))["status_since"] == "2006-10-23"


async def test_an_oregon_company_gathers_its_rows_and_lists(portal):
    row = await one(portal, "OR", 301)
    assert (row["name"], row["registered"], row["status"]) == (
        "FIR ROOFING LLC",
        "2026-11-10",
        "Active",
    )
    assert (row["county"], row["renewal_due"]) == ("Multnomah", "2027-11-10")
    assert (row["address"], row["formation_place"]) == ("7 Pine St, PORTLAND, OR, 97205", "Oregon")
    assert row["address_label"].startswith("A person named here")
    assert (row["mailing_name"], row["mailing_address"]) == (
        "JANE Q SAMPLE",
        "PO Box 7, PORTLAND, OR, 97205",
    )
    assert row["mailing_address_label"].startswith("This party is a person")
    assert [(p["name"], p["designation"]) for p in row["principals"]] == [
        ("KIM EXAMPLE", "MANAGER"),
        ("SAM EXAMPLE", "MEMBER"),
    ]
    assert row["principals"][1]["address"] == "4 Home Ln, PORTLAND, OR, 97206"
    assert [(a["name"], a["party_type"]) for a in row["agents"]] == [("JANE Q SAMPLE", "person")]
    assert "designation" not in row["agents"][0]
    assert row["register_page"] == "https://register.example.org/301"
    assert "filing_count" not in row


async def test_an_oregon_office_can_come_from_the_monthly_list(portal):
    row = await one(portal, "OR", 304)
    assert row["address"] == "2 Rain Rd, SEATTLE, WA, 98101"
    assert (row["zip_code"], row["formation_place"]) == ("98101", "Washington")


async def test_an_oregon_brand_and_a_nonprofit(portal):
    brand = await one(portal, "OR", 302)
    assert brand["principals"] == [
        {
            "name": "FIR ROOFING LLC",
            "party_type": "organization",
            "designation": "AUTHORIZED REPRESENTATIVE",
            "address": "7 Pine St, PORTLAND, OR, 97205",
            "party_business_id": "301",
        }
    ]
    helpers = await one(portal, "OR", 303)
    assert helpers["nonprofit_type"] == "PUBLIC BENEFIT"
    assert [p["designation"] for p in helpers["principals"]] == ["PRESIDENT"]
    assert "county" not in helpers
    assert not any(portal.asked(month) for month in MONTHS)


async def test_a_colorado_company(portal):
    row = await one(portal, "CO", 401)
    assert (row["name"], row["status"], row["registered"]) == (
        "Aspen Tile LLC",
        "Good Standing",
        "2026-12-02",
    )
    assert (row["business_type"], row["business_type_code"]) == (
        "LIMITED LIABILITY COMPANY",
        "DLLC",
    )
    assert row["agents"] == [
        {
            "name": "Jane Sample",
            "party_type": "person",
            "address": "5 Peak Drive, Unit 1, Fort Collins, CO, 80521",
            "address_label": "This party is a person. The address may be a home.",
            "organization": "Hart & Sample LLP",
            "mailing_address": "PO Box 5, Fort Collins, CO, 80521",
        }
    ]
    assert row["address_label"].startswith("A person named here")
    assert row["trade_names"] == [{"name": "Aspen Tile Outlet", "registered": "2026-12-05"}]


@pytest.mark.parametrize(
    ("number", "name", "since", "labelled"),
    [
        (402, "Aspen Rentals, Inc.", "2025-10-01", True),
        (403, "Aspen Old Inc.", "2019-03-02", False),
    ],
)
async def test_colorado_writes_the_end_into_the_name(portal, number, name, since, labelled):
    row = await one(portal, "CO", number)
    assert (row["name"], row["status_since"]) == (name, since)
    assert ("status_label" in row) is labelled


async def test_colorado_history_gives_former_names(portal):
    row = await one(portal, "CO", 404)
    assert row["former_names"] == ["Aspen First LLC"]
    assert [filing["document"] for filing in row["filings"]] == [
        "File Report",
        "Statement of Trade Name",
        "Statement of Change",
        "Articles of Organization",
    ]
    assert row["filings"][2]["comment"] == "New name"


async def test_a_colorado_trade_name_names_its_owner(portal):
    result = await ask(portal, GET, state="CO", business_id="502")
    row = result.data["company"]
    assert (row["name"], row["business_type"]) == ("Jane's Pies", "TRADE NAME")
    assert row["principals"][0]["name"] == "Jane Sample"
    assert row["principals"][0]["designation"] == "TRADE NAME OWNER"
    assert row["address_label"].startswith("A person named here")
    assert "owner_business_id" not in row
    assert result.primitives[0].legal_name is None
    owned = await one(portal, "CO", 501)
    assert (owned["owner_business_id"], owned["effective"]) == ("401", "2026-12-04")


async def test_a_company_that_is_not_there(portal):
    with pytest.raises(ResourceNotFound, match="Oregon publishes active businesses only"):
        await ask(portal, GET, state="OR", business_id="999")
    with pytest.raises(ResourceNotFound, match=r"no company with ID 999.*companies\.search\.$"):
        await ask(portal, GET, state="CO", business_id="999")


# People


async def people(portal: Portal, name: str, **options: Any) -> list[tuple[str, str, str]]:
    result = await ask(portal, PEOPLE, name=name, **options)
    return [
        (row["company"]["business_id"], row["role"], row["name"]) for row in result.data["people"]
    ]


@pytest.mark.parametrize(
    ("typed", "options", "expected"),
    [
        ("jane sample", {}, {"101", "201", "301", "303", "401", "502"}),
        ("SAMPLE, JANE", {"state": "CO"}, {"401", "502"}),
        ("Jane Q. Sample", {"state": "OR"}, {"301", "303"}),
        ("jane sample", {"role": "principal"}, {"201", "303", "502"}),
        ("jane sample", {"role": "agent"}, {"301", "401"}),
        ("jane sample", {"role": "mail_contact"}, {"101", "301"}),
        ("jane sample", {"city": "salem"}, {"303"}),
        ("jan sample", {}, set()),
        ("kim example", {}, {"301"}),
        ("hart and sample", {}, {"102", "201", "402"}),
        ("Fir Roofing", {}, {"302"}),
    ],
)
async def test_people_match_on_whole_words(portal, typed, options, expected):
    assert {row[0] for row in await people(portal, typed, **options)} == expected


async def test_a_company_without_filing_addresses_still_names_its_people(portal):
    portal.add(
        "n9v6-gdp6",
        ny(
            160,
            "GAP RENTALS INC",
            "2021-10-13",
            registered_agent_name="SAMPLEBIZ.COM, INC.",
            dos_process_name="C/O LEE EXAMPLE",
            chairman_name="KIM EXAMPLE",
            **place("registered_agent", "1 Main St", "-", "ONEIDA", "NY", "13421"),
        ),
    )
    for typed in ("SampleBiz.com, Inc.", "samplebiz com", "SAMPLEBIZ.COM"):
        assert await people(portal, typed) == [("160", "agent", "SAMPLEBIZ.COM, INC.")]
    assert await people(portal, "lee example", state="NY") == [
        ("160", "mail_contact", "LEE EXAMPLE")
    ]
    result = await ask(portal, PEOPLE, name="kim example", state="NY", role="principal")
    (row,) = result.data["people"]
    assert (row["name"], "role_label" in row) == ("KIM EXAMPLE", False)
    assert await people(portal, "kim example", state="NY", role="agent") == []
    assert "July 2021 to January 2023" in result.data["missing_by_state"]["NY"]


@pytest.mark.parametrize(
    ("spellings", "expected"),
    [
        (("Tim O'Sample", "Tim OSample", "Tim O Sample", "O' Sample, Tim"), {"170", "171", "172"}),
        (("D'Example Law", "DExample Law", "D Example Law"), {"173", "174"}),
        (("Jo McSample", "Jo Mc Sample"), {"175", "176"}),
        (("JQ Holdings", "J.Q. Holdings", "J Q Holdings"), {"177", "178"}),
        (("Tim Sample",), {"179"}),
    ],
)
async def test_a_split_name_is_found_in_every_spelling(portal, spellings, expected):
    names = (
        *("TIM O'SAMPLE", "TIM OSAMPLE", "TIM O SAMPLE", "D'EXAMPLE LAW PC", "DEXAMPLE LAW PC"),
        *("JO MC SAMPLE", "JO MCSAMPLE", "J Q HOLDINGS", "JQ HOLDINGS", "TIM SAMPLE"),
    )
    for number, name in enumerate(names, 170):
        portal.add("2tms-hftb", ny_place(number, "p", "2020-01-01", "2", name))
        portal.add("n9v6-gdp6", ny(number, f"HOLDER {number}", "2001-01-01"))
    for typed in spellings:
        found = {row[0] for row in await people(portal, typed, state="NY")}
        assert found >= expected if typed == "Tim Sample" else found == expected, typed


async def test_one_person_in_two_roles_is_one_answer(portal):
    result = await ask(portal, PEOPLE, name="jane sample", state="OR", city="Portland")
    (row,) = result.data["people"]
    assert (row["role"], [other["role"] for other in row["other_entries"]]) == (
        "agent",
        ["mail_contact"],
    )
    assert (result.data["total"], result.page.next_cursor) == (1, None)
    assert "Two people can share a name" in result.data["note"]
    item = result.primitives[0]
    assert (item.kind, item.roles) == ("person", ["Agent"])
    assert item.affiliations == ["FIR ROOFING LLC"]
    assert item.summary == "Agent of FIR ROOFING LLC"


async def test_a_role_that_someone_else_holds_now_is_marked(portal):
    result = await ask(portal, PEOPLE, name="rob example", state="NY")
    (row,) = result.data["people"]
    assert row["last_reported"] == "2015-01-01"
    assert row["role_label"] == "The newest filing for this role names someone else."
    now = await ask(portal, PEOPLE, name="pat sample", state="NY")
    assert [("role_label" in row, row["address"][:3]) for row in now.data["people"]] == [
        (False, "350")
    ]


async def test_a_firm_is_an_organization(portal):
    result = await ask(portal, PEOPLE, name="hart sample", state="CO")
    assert [(item.kind, item.name) for item in result.primitives] == [
        ("organization", "Hart & Sample LLP")
    ]
    assert "address_label" not in result.data["people"][0]


async def test_people_pages_ceiling_and_empty_answer(portal, monkeypatch):
    first = await ask(portal, PEOPLE, name="jane sample", limit=2)
    assert (first.page.total, first.page.next_cursor) == (6, "2")
    names = [await people(portal, "jane sample", limit=2, offset=n) for n in (0, 2, 4)]
    assert len({row for page in names for row in page}) == 6
    empty = await ask(portal, PEOPLE, name="nobody known")
    assert "No person or firm fits this search" in empty.data["note"]
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    full = await ask(portal, PEOPLE, name="jane sample", state="OR")
    assert full.data["total"] is None
    assert "More than 1 Oregon rows hold these words" in full.data["note"]


# The portals


async def test_the_token_is_sent_only_when_it_is_set(portal):
    await ask(portal, SEARCH)
    assert all("x-app-token" not in request.headers for request in portal.requests)
    portal.requests.clear()
    await ask(portal, SEARCH, token="sample-token")
    assert all(request.headers["x-app-token"] == "sample-token" for request in portal.requests)


async def test_one_state_that_fails_does_not_hide_the_others(portal):
    portal.broken[NY] = httpx.Response(403, text="Forbidden")
    result = await ask(portal, SEARCH, name="aspen tile")
    assert [row["business_id"] for row in result.data["companies"]] == ["401", "501"]
    assert result.data["total"] is None
    assert "New York did not answer" in result.data["not_searched"]["NY"]
    with pytest.raises(UpstreamError):
        await ask(portal, SEARCH, name="aspen tile", state="NY")


async def test_portal_errors(monkeypatch):
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)

    def answer(status: int, **kwargs: Any):
        return lambda _: httpx.Response(status, **kwargs)

    get = {"state": "OR", "business_id": "1"}
    slow = answer(429, headers={"Retry-After": "90"})
    with pytest.raises(UpstreamRateLimited, match="PERGAMON_SOCRATA_APP_TOKEN") as limited:
        await ask(slow, GET, **get)
    assert limited.value.headers["Retry-After"] == "90"
    with pytest.raises(UpstreamRateLimited, match="rate-limited"):
        await ask(slow, GET, **get, token="sample-token")
    with pytest.raises(UpstreamRejected, match="No such column"):
        await ask(answer(400, json={"message": "No such column"}), GET, **get)
    with pytest.raises(UpstreamError):
        await ask(answer(500), GET, **get)


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"name": "!!"}),
        (SEARCH, {"state": "NV"}),
        (SEARCH, {"state": []}),
        (SEARCH, {"city": "97205"}),
        (SEARCH, {"county": "123"}),
        (SEARCH, {"zip_code": "9720"}),
        (SEARCH, {"street": "Fifth Avenue"}),
        (SEARCH, {"street": "350"}),
        (SEARCH, {"street": "One"}),
        (SEARCH, {"street": "350, Fifth Avenue"}),
        (SEARCH, {"business_type": "bank"}),
        (SEARCH, {"registered_from": "2026-02-01", "registered_to": "2026-01-01"}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"offset": 10_001}),
        (SEARCH, {"colour": "red"}),
        (GET, {"state": "NY", "business_id": "1' or '1"}),
        (GET, {"business_id": "1"}),
        (GET, {"state": "NY", "business_id": "1", "filing_limit": 501}),
        (PEOPLE, {}),
        (PEOPLE, {"name": "--"}),
        (PEOPLE, {"name": "jane sample", "role": "boss"}),
        (PEOPLE, {"name": "jane sample", "limit": 0}),
    ],
)
async def test_bad_options_never_reach_the_portal(portal, capability, options):
    with pytest.raises(ValidationError):
        await ask(portal, capability, **options)
    assert portal.requests == []


def _renamed(portal: Portal, *columns: str) -> Any:
    """The portal, but its rows no longer have these columns."""

    def handler(request: httpx.Request) -> httpx.Response:
        rows = portal(request).json()
        kept = [{k: v for k, v in row.items() if k not in columns} for row in rows]
        return httpx.Response(200, json=kept)

    return handler


@pytest.mark.parametrize(
    ("state", "columns"),
    [
        ("NY", ["dos_id", "id"]),
        ("OR", ["registry_number", "id"]),
        ("CO", ["entityid", "id"]),
    ],
)
async def test_rows_without_a_company_number_are_an_error(portal, state, columns):
    with pytest.raises(UpstreamError) as error:
        await ask(_renamed(portal, *columns), SEARCH, state=state)
    assert not isinstance(error.value, ResourceNotFound)


async def test_an_empty_table_is_no_error(portal):
    result = await ask(lambda _: httpx.Response(200, json=[]), SEARCH, state="CO", name="oak")
    assert result.data["companies"] == [] and "could not be read" not in result.data["note"]


async def test_people_without_a_known_role_are_an_error(portal):
    with pytest.raises(UpstreamError, match="known role"):
        await ask(_renamed(portal, "addr_type"), PEOPLE, state="NY", name="jane sample")


async def test_no_match_next_to_a_register_that_failed_is_not_a_clear_no(portal):
    portal.broken[NY] = httpx.Response(200, html="<html>Access denied</html>")
    result = await ask(portal, SEARCH, name="zzqx unheard of")
    assert result.data["companies"] == [] and result.data["total"] is None
    assert result.data["not_searched"].keys() == {"NY", "OR"}
    assert "did not answer" in result.data["not_searched"]["NY"]
    assert "fits in the registers that answered" in result.data["note"]


async def test_x6_a_register_that_failed_makes_the_answer_partial(portal):
    """Rows of one state came, so nothing looks wrong unless the answer says it."""
    portal.broken[NY] = httpx.Response(403, text="Forbidden")
    result = await ask(portal, SEARCH, name="aspen tile")
    assert result.data["companies"] and result.data["did_not_answer"] == ["NY"]
    assert "New York did not answer, so this is not the full list" in result.data["note"]
    # A kept answer would go on hiding the state after it is back.
    assert result.cache_ttl_seconds == 0
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(portal), resolve_dns=False)
    registry = ProviderRegistry(build_adapters(settings, http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    call = RecordCall(
        provider="state-company-registers",
        capability=SEARCH,
        options={"name": "aspen tile", "state": ["NY", "OR", "CO"]},
    )
    request = RecordsRequest(calls=[call])
    read = await Research(registry, gateway, 10).read(request, "test")
    assert read.status == "partial" and "New York did not answer" in read.sources[0].limitations
    portal.broken.clear()
    read = await Research(registry, gateway, 10).read(request, "test")
    assert read.status == "complete"


async def test_x6_a_row_that_was_not_read_is_not_asked_twice(portal, monkeypatch):
    """The next page starts after every row of this one, readable or not."""
    first = await ask(portal, SEARCH, limit=3)
    second = await ask(portal, SEARCH, limit=3, offset=3)
    lost = first.data["companies"][1]["business_id"]
    load = module.StateCompaniesAdapter._records

    async def without_one(self, portals, keys):
        held = await load(self, portals, keys)
        return {key: facts for key, facts in held.items() if key[1] != lost}

    monkeypatch.setattr(module.StateCompaniesAdapter, "_records", without_one)
    short = await ask(portal, SEARCH, limit=3)
    assert len(short.data["companies"]) == 2 and "1 of 3 rows" in short.data["note"]
    assert short.page.next_cursor == "3"
    again = await ask(portal, SEARCH, limit=3, offset=int(short.page.next_cursor))
    assert again.data["companies"] == second.data["companies"]


async def test_x1_a_company_without_a_website_keeps_its_register_facts(portal):
    """A state register gives no website. Its rows still name the source of every fact."""
    result = await ask(portal, SEARCH, name="fir roofing", state="OR")
    [company] = result.data["companies"]
    assert company["business_id"] == "301" and company["registered"] == "2026-11-10"
    assert company["record_url"].startswith("https://")
    assert "PORTLAND" in company["address"]
    [item] = result.primitives
    assert item.website is None and item.url == company["record_url"]
    assert "301" in item.identifiers.values()


# A part that fails does not take the rest with it


DOWN = [
    httpx.Response(500, text="Down"),
    httpx.Response(403, text="Forbidden"),
    httpx.Response(200, text="<html>Try later</html>"),
]


async def through_the_gateway(portal: Portal, capability: str, **options: Any) -> Any:
    """The full answer, the short records, and the full answer once the portal is well again."""
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(portal), resolve_dns=False)
    registry = ProviderRegistry(build_adapters(settings, http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    call = {"provider": "state-company-registers", "capability": capability, "options": options}
    try:
        whole = await gateway.execute(ExecuteRequest(**call), request_id="test")
        request = RecordsRequest(calls=[RecordCall(**call)])
        short = await Research(registry, gateway, 10).read(request, "test")
        portal.broken.clear()
        healed = await gateway.execute(ExecuteRequest(**call), request_id="test")
    finally:
        await http.close()
    return whole, short, healed


@pytest.mark.parametrize("reply", DOWN)
@pytest.mark.parametrize(
    ("broken", "options", "missing"),
    [
        ("u7sb-g482 select * where", {"state": "CO", "name": "aspen tile"}, "trade names"),
        ("casm-dbbj", {"state": "CO", "name": "aspen tile"}, "former names"),
        ("4ykn-tg5h select *", {"state": "CO", "name": "aspen tile"}, "full records"),
        ("4ykn-tg5h select count", {"state": "CO"}, "number of matches"),
        ("2tms-hftb", {"state": "NY", "name": "oak street bakery"}, "addresses in filings"),
        ("63wc-4exh", {"state": "NY", "name": "oak street bakery"}, "former names"),
        ("k4vb-judh", {"state": "NY", "name": "oak street bakery"}, "newest filings"),
        ("6g49-bcrm", {"state": "OR", "name": "fir roofing"}, "counties"),
        ("esjy-u4fc", {"state": "OR", "name": "fir roofing"}, "owners and officers"),
    ],
)
async def test_x5_a_second_table_that_fails_keeps_the_companies(
    portal, reply, broken, options, missing
):
    """The main table answered. What the other table holds is unknown, and the answer says so."""
    before = await ask(portal, SEARCH, **options)
    portal.broken[broken] = reply
    whole, short, healed = await through_the_gateway(portal, SEARCH, **options)
    numbers = [row["business_id"] for row in before.data["companies"]]
    assert numbers and [row["business_id"] for row in whole.data["companies"]] == numbers
    assert missing in whole.data["not_read"][options["state"]]
    assert "unknown and not absent" in whole.data["note"]
    assert "did_not_answer" not in whole.data and options["state"] not in whole.data["not_searched"]
    assert whole.partial and short.status == "partial"
    assert len(short.sources[0].records) == len(numbers)
    # The answer was not kept, so the same call is whole once the table is back.
    assert not healed.partial and healed.data == before.data


async def test_x5_one_register_without_full_records_keeps_the_other(portal):
    portal.broken["4ykn-tg5h select *"] = httpx.Response(403, text="Forbidden")
    result = await ask(portal, SEARCH, name="aspen tile")
    rows = {row["business_id"]: row for row in result.data["companies"]}
    assert rows["401"]["name"] and rows["401"]["registered"] and "status" not in rows["401"]
    assert rows["401"]["record_url"].endswith("4ykn-tg5h.json?entityid=401")


async def test_x5_a_company_is_not_unknown_because_its_filings_failed(portal):
    portal.broken["casm-dbbj"] = httpx.Response(500, text="Down")
    result = await ask(portal, GET, state="CO", business_id="401")
    company = result.data["company"]
    assert company["status"] == "Good Standing" and "filing_count" not in company
    assert "filings" in result.data["not_read"]["CO"] and result.partial
    # A closed New York company is only in the filings, so this stays an error and no clear no.
    portal.broken = {"63wc-4exh": httpx.Response(403, text="Forbidden")}
    closed = await ask(portal, SEARCH, name="birch", state="NY", status="any")
    assert closed.partial and "closed companies" in closed.data["not_read"]["NY"]
    with pytest.raises(UpstreamError) as error:
        await ask(portal, GET, state="NY", business_id="999999")
    assert not isinstance(error.value, ResourceNotFound)
    with pytest.raises(UpstreamError):
        await ask(portal, SEARCH, name="birch", state="NY", status="closed")


async def test_x5_people_stay_when_a_list_or_their_companies_fail(portal):
    before = await ask(portal, PEOPLE, name="jane sample")
    names = [(row["name"], row["role"]) for row in before.data["people"]]
    for broken in ("n9v6-gdp6 select * where dos_id", "8kyv-b2kw", "u7sb-g482"):
        portal.broken = {broken: httpx.Response(403, text="Forbidden")}
        result = await ask(portal, PEOPLE, name="jane sample")
        assert result.partial and result.data["people"], broken
        assert result.data["total"] is None or broken.startswith("n9v6")
        assert "did_not_answer" not in result.data
    portal.broken = {"n9v6-gdp6 select * where dos_id": httpx.Response(403, text="Forbidden")}
    result = await ask(portal, PEOPLE, name="jane sample")
    assert [(row["name"], row["role"]) for row in result.data["people"]] == names
    [first, *_] = [row for row in result.data["people"] if row["company"]["register_state"] == "NY"]
    assert first["company"]["business_id"] and "role_label" not in first
    assert not any("no longer listed" in (item.summary or "") for item in result.primitives)


# What was left out, and who said it


async def test_x1_closed_companies_that_fit_less_well_are_counted(portal):
    """Two companies have a longer name than was asked for, and one of them is delinquent."""
    portal.add("4ykn-tg5h", co(406, "Larch Sample Services LLC", "2014-01-06"))
    portal.add("4ykn-tg5h", co(407, "Larch Sample of Utah LLC", "2000-01-06", "Delinquent"))
    result = await ask(portal, SEARCH, state="CO", name="Larch Sample")
    assert [row["business_id"] for row in result.data["companies"]] == ["406"]
    assert (
        "0 that are closed or delinquent have it. 1 more with a longer name"
        in (result.data["note"])
    )
    every = await ask(portal, SEARCH, state="CO", name="Larch Sample", status="any")
    assert {row["business_id"] for row in every.data["companies"]} == {"406", "407"}
    # With an active company of the name the closed ones are told too.
    portal.add("4ykn-tg5h", co(408, "Larch Sample LLC", "2015-01-06"))
    result = await ask(portal, SEARCH, state="CO", name="Larch Sample")
    assert "hold these words and are left out: 1. Set status to any" in result.data["note"]


async def test_x1_an_answer_credits_only_the_registers_it_read(portal):
    result = await ask(portal, SEARCH, state="CO", name="aspen tile")
    assert result.attribution == "Colorado Department of State"
    both = await ask(portal, SEARCH, state=["NY", "CO"], name="aspen tile")
    assert both.attribution == ("New York State Department of State, Colorado Department of State")
    company = await ask(portal, GET, state="CO", business_id="401")
    assert company.attribution == "Colorado Department of State"


@pytest.mark.parametrize("state", ["NY", "OR", "CO", "TX", "IA", "PA"])
def test_x1_every_register_says_that_it_has_no_website(state):
    assert "website" in module._GAPS[state]


async def test_an_empty_answer_with_an_unread_table_proves_nothing(portal):
    portal.broken["casm-dbbj"] = httpx.Response(403, text="Forbidden")
    result = await ask(portal, SEARCH, name="willow zinc", state="CO")
    assert result.data["companies"] == [] and result.partial
    assert "fits in what could be read, so this is not evidence" in result.data["note"]
    portal.broken.clear()
    result = await ask(portal, SEARCH, name="willow zinc", state="CO")
    assert not result.partial and "what could be read" not in result.data["note"]


async def test_a_page_goes_on_when_the_number_of_matches_did_not_come(portal):
    whole = await ask(portal, SEARCH, state="CO", limit=10)
    assert whole.data["total"] > 1
    portal.broken["4ykn-tg5h select count"] = httpx.Response(403, text="Forbidden")
    first = await ask(portal, SEARCH, state="CO", limit=1)
    assert first.data["total"] is None and first.page.next_cursor == "1"
    second = await ask(portal, SEARCH, state="CO", limit=1, offset=1)
    found = [row["business_id"] for one in (first, second) for row in one.data["companies"]]
    assert found == [row["business_id"] for row in whole.data["companies"][:2]]


async def test_closed_companies_need_their_filings(portal):
    """A search for closed New York companies has nothing else, so a gap is an error."""
    asked = {"name": "birch", "state": "NY", "status": "closed"}
    assert await ids(portal, **asked)
    portal.broken["63wc-4exh select * where corpid_num"] = httpx.Response(403, text="Forbidden")
    with pytest.raises(UpstreamError):
        await ask(portal, SEARCH, **asked)


async def test_a_search_by_street_gives_no_total_when_one_spelling_did_not_come(portal):
    for number, street in ((410, "ONE SAMPLE PLAZA"), (411, "1 Sample Plaza")):
        portal.add("4ykn-tg5h", co(number, "Tower LLC", "2020-01-01", principaladdress1=street))
    whole = await ask(portal, SEARCH, street="1 Sample Plaza", state="CO")
    assert whole.data["total"] == 2 and not whole.partial
    portal.broken["search 'ONE SAMPLE"] = httpx.Response(403, text="Forbidden")
    result = await ask(portal, SEARCH, street="1 Sample Plaza", state="CO")
    assert [row["business_id"] for row in result.data["companies"]] == ["411"]
    assert result.data["total"] is None and result.partial
    assert "some spellings of the name" in str(result.data["not_read"])
