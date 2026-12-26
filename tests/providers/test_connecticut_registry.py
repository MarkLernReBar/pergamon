from __future__ import annotations

import re
import sqlite3
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers import connecticut_registry as module
from pergamon.providers.connecticut_registry import build_adapters

SEARCH, GET, PEOPLE, LIENS = (
    "businesses.search",
    "businesses.get",
    "principals.search",
    "liens.search",
)
FLAGS = {column: False for column in module._OWNER_COLUMNS.values()}


def key(number: int) -> str:
    return f"001eq{number:013d}"


def day(text: str) -> str:
    return f"{text}T00:00:00.000"


def business(number: int, name: str, registered: str, **over: Any) -> dict[str, Any]:
    return {
        "id": key(number),
        "name": name,
        "accountnumber": f"{number:07d}",
        "business_type": "LLC",
        "status": "Active",
        "date_registration": day(registered),
        "billingstreet": f"{number} Example St",
        "billingcity": "Hartford",
        "billingstate": "CT",
        "billingpostalcode": "06103",
        "billingcountry": "United States",
        "mailing_address": f"{number} Example St , ,Hartford ,CT ,United States ,06103",
        "citizenship": "Domestic",
        **FLAGS,
        **over,
    }


def person(link: str, number: int, first: str, last: str, **over: Any) -> dict[str, Any]:
    return {
        link: key(number),
        "name__c": f"{first} {last}".strip(),
        "firstname": first,
        "lastname": last,
        "business_street_address_1": f"{number} Example St",
        "business_city": "Hartford",
        "business_state": "CT",
        "business_zip_code": "06103",
        "business_country": "United States",
        **over,
    }


def home(street: str, city: str) -> dict[str, str]:
    return {
        "residence_street_address_1": street,
        "residence_city": city,
        "residence_state": "CT",
        "residence_zip_code": "06107",
        "residence_country": "United States",
    }


def lien(number: str, filing: str, filed: str, **over: Any) -> dict[str, Any]:
    return {
        "id_lien_flng_nbr": number,
        "id_ucc_flng_nbr": filing,
        "lien_status": "Active",
        "cd_flng_type": "ORIG FIN STMT" if number == filing else "AMENDMENT",
        "tx_lien_descript": "OFS",
        "debtor_nm_bus": "OAK STREET BAKERY LLC",
        "debtor_ad_str1": "1 Example St",
        "debtor_ad_city": "Hartford",
        "debtor_ad_state": "CT",
        "debtor_ad_zip": "06103",
        "sec_party_nm_bus": "Sample Tractor Credit Corporation",
        "sec_party_ad_str1": "9 Lender Way",
        "sec_party_ad_city": "Dallas",
        "sec_party_ad_state": "TX",
        "sec_party_ad_zip": "75001",
        "dt_lapse": day("2031-03-01"),
        "dt_accept": day(filed),
        "qt_pages": "0",
        **over,
    }


TABLES: dict[str, list[dict[str, Any]]] = {
    module.BUSINESSES: [
        business(
            1,
            "Oak Street Bakery LLC",
            "2026-12-01",
            business_email_address="owner@mail.example.org",
            naics_code="Retail Bakeries (311811)",
            naics_sub_code="722511",
            woman_owned_organization=True,
            sub_status="Annual report due",
            total_authorized_shares="200",
        ),
        business(
            2,
            "O'BRIEN HEALTH CARE PARTNERS, L.L.C.",
            "2026-11-15",
            billingcity="W. HARTFORD",
            billingpostalcode="06107-1234",
            naics_code="621111",
            woman_owned_organization=True,
            veteran_owned_organization=True,
        ),
        business(
            3,
            "PINE FUNDING, INC.",
            "2026-10-01",
            billingstate="NY",
            citizenship="Foreign",
            billingcity="Hartford",
            business_type="Stock",
            naics_code="Full-Service Restaurants (722511)",
            naics_sub_code="000000",
        ),
        business(
            4,
            "OAK HARDWARE LIMITED PARTNERSHIP",
            "2001-05-05",
            status="Dissolved",
            billingcity="Hartford, CT 06103",
        ),
        business(
            5,
            "M&T SAMPLE GROUP LLC",
            "2020-02-02",
            billingstreet=None,
            billingcity=None,
            billingstate=None,
            billingpostalcode=None,
            billingcountry=None,
            mailing_address="5 Post Rd ,2 ,Norwalk ,CT ,United States ,06850-0001",
        ),
        business(
            6,
            "SHARED ID ONE LLC",
            "0001-01-01",
            accountnumber="0000000",
            status="Rejected",
            billingcity="Norwich",
        ),
        business(
            7,
            "SHARED ID TWO LLC",
            "0001-01-01",
            accountnumber="0000000",
            status="Rejected",
            billingcity="Norwich",
        ),
        business(8, "MT. ELM SERVICE CORPORATION", "2019-09-09", billingcity="Norwalk"),
    ],
    module.PRINCIPALS: [
        person("business_id", 1, "Jane Q", "Sample", **home("4 Home Ln", "West Hartford")),
        person("business_id", 1, "Pat", "O'Brien", **home("1 Example St", "Hartford")),
        person("business_id", 2, "JANE", "SAMPLE", designation="Officer;Director"),
        person("business_id", 4, "Roberta", "Sample"),
        {
            "business_id": key(3),
            "name__c": "OAK STREET HOLDINGS, LLC",
            "residence_internationaladdress": "7 Sample Quay, Exampleton",
        },
        {"name__c": "JANE SAMPLE", "firstname": "JANE", "lastname": "SAMPLE"},
    ],
    module.AGENTS: [
        *(
            person(
                "business_key",
                1,
                "Jane",
                "Sample",
                type="Individual",
                agent_phone="8605550100",
                email="jane@mail.example.org",
                create_dt=stamp,
                **home("4 Home Ln", "West Hartford"),
            )
            for stamp in ("a", "b")
        ),
        {
            "business_key": key(2),
            "name__c": "SAMPLE AGENT SERVICE COMPANY",
            "type": "Business",
            "agent_phone": "8605550199",
            "agent_account_alei": "US-CT.BER:0000008",
            "mailing_city": "Norwalk",
        },
    ],
    module.FILINGS: [
        {"account": key(1), "name": "OLD-1", "type": "Agent", "volume": "12", "pages": "0"},
        {
            "account": key(1),
            "name": "BF-1",
            "filing_date": day("2026-12-01"),
            "type": "Business Formation",
            "physical_filing": False,
        },
        {
            "account": key(1),
            "name": "BF-2",
            "filing_date": day("2026-12-20"),
            "type": "Annual Report",
            "report_year": "2026",
            "physical_filing": True,
        },
    ],
    module.NAMES: [
        {
            "unique_key": key(1),
            "business_name_old": "Maple Avenue Bread LLC",
            "business_name_new": "Oak Street Bakery LLC",
            "name_change_date": day("2026-12-05"),
        },
        {
            "unique_key": key(4),
            "business_name_old": "MAPLE TOOLS, INC.",
            "business_name_new": "OAK HARDWARE LIMITED PARTNERSHIP",
        },
    ],
    module.LIENS: [
        lien("0000000010", "0000000010", "2026-03-01"),
        lien(
            "0000000010",
            "0000000015",
            "2026-06-01",
            sec_party_nm_bus="CORPORATION SERVICE COMPANY, AS REPRESENTATIVE",
        ),
        lien("0000000010", "0000000015", "2026-06-01", debtor_nm_bus="Oak Street Two LLC"),
        lien(
            "0000000020",
            "0000000020",
            "2026-04-01",
            tx_lien_descript="IRS",
            sec_party_nm_bus="IRS Hartford Connecticut",
            dt_lapse=day("9999-12-31"),
            debtor_ad_city="East Hartford",
        ),
        lien(
            "0000000030",
            "0000000030",
            "2025-01-01",
            debtor_nm_bus=None,
            debtor_nm_first="JANE",
            debtor_nm_mid="Q",
            debtor_nm_last="SAMPLE",
            debtor_nm_suff="JR",
            sec_party_nm_bus="M&T BANK",
            dt_lapse=day("2025-12-31"),
        ),
        {**lien("x", "0000000099", "2026-06-06"), "id_lien_flng_nbr": None},
    ],
}


class Portal:
    """Answers the portal's query language from the rows above through SQLite."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.execute("pragma case_sensitive_like = on")
        self.asked: list[tuple[str, str]] = []
        self.requests: list[httpx.Request] = []
        for table, rows in TABLES.items():
            columns = sorted(set().union(*rows) | set(self.columns(table)))
            self.db.execute(f'create table "{table}" (rid, {",".join(columns)})')
            self.add(table, *rows)

    def add(self, table: str, *rows: dict[str, Any]) -> None:
        ((number,),) = self.db.execute(f'select count(*) from "{table}"')
        for row in rows:
            values = [f"row-{number}", *row.values()]
            marks = ",".join("?" * len(values))
            self.db.execute(f'insert into "{table}" (rid,{",".join(row)}) values ({marks})', values)
            number += 1

    @staticmethod
    def columns(table: str) -> tuple[str, ...]:
        people = (*module._PERSON_STREET, *module._HOME)
        return {
            module.PRINCIPALS: people,
            module.AGENTS: (*people, "mailing_city"),
            module.LIENS: ("sec_party_nm_first", "sec_party_nm_mid", "sec_party_nm_last"),
        }.get(table, ())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        found = re.fullmatch(r"/resource/([a-z0-9-]+)\.json", request.url.path)
        assert found and request.url.host == "data.ct.gov"
        table, soql = found[1], request.url.params["$query"]
        self.asked.append((table, soql))
        sql = soql.replace(":id", "rid")
        sql = re.sub(r"((?:<=|>) '\d{4}-\d\d-\d\d)'", r"\1T00:00:00.000'", sql)
        source = f'"{table}"'
        for step in sql.split(" |> "):
            head, *rest = re.split(r" (where|order by|group by|limit) ", f"{step} ", maxsplit=1)
            source = f"({head} from {source} {' '.join(rest)})"
        cursor = self.db.execute(f"select * from {source}")
        names = [column[0] for column in cursor.description]
        rows = [
            {
                name: bool(value) if name in {*FLAGS, "physical_filing"} else str(value)
                for name, value in zip(names, row, strict=True)
                if value is not None
            }
            for row in cursor.fetchall()
        ]
        headers = {"last-modified": "Thu, 24 Dec 2026 20:44:37 GMT"}
        return httpx.Response(200, json=rows, headers=headers)


@pytest.fixture
def portal(monkeypatch: pytest.MonkeyPatch) -> Portal:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(module, "_MAILBOXES", frozenset({"mail.example.org"}))
    return Portal()


async def ask(handler, capability: str, **options: Any):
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


async def names(portal: Portal, **options: Any) -> list[str]:
    result = await ask(portal, SEARCH, **options)
    return [row["name"].split(" ")[0] for row in result.data["businesses"]]


async def test_search_returns_the_published_facts_newest_first(portal):
    result = await ask(portal, SEARCH, town="Hartford", limit=1)
    row = result.data["businesses"][0]
    assert row == {
        "name": "Oak Street Bakery LLC",
        "business_id": "0000001",
        "registry_key": key(1),
        "status": "Active",
        "sub_status": "Annual report due",
        "business_type": "LLC",
        "registered": "2026-12-01",
        "email": "owner@mail.example.org",
        "email_label": "This looks like a personal mailbox.",
        "city": "Hartford",
        "state": "CT",
        "zip_code": "06103",
        "address": "1 Example St, Hartford, CT, 06103",
        "mailing_address": "1 Example St, Hartford, CT, 06103",
        "woman_owned": True,
        "veteran_owned": False,
        "minority_owned": False,
        "disability_owned": False,
        "lgbtqi_owned": False,
        "authorized_shares": 200,
        "citizenship": "Domestic",
        "industry": "Retail Bakeries",
        "naics_code": "311811",
        "naics_sub_code": "722511",
        "record_url": f"https://data.ct.gov/resource/n7gp-d28j.json?id={key(1)}",
    }
    assert result.data["total"] == 2 and result.page.next_cursor == "1"
    assert result.data["table_updated"] == "2026-12-24"
    assert "false can also mean no answer" in result.data["note"]
    assert result.source_urls == ["https://data.ct.gov/d/n7gp-d28j"]
    item = result.primitives[0]
    assert item.kind == "organization" and item.industry == "Retail Bakeries"
    assert item.identifiers["ct_business_id"] == "0000001"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"town": "west hartford, CT"}, ["O'BRIEN"]),
        ({"town": "W Hartford"}, ["O'BRIEN"]),
        ({"town": "Hartford", "status": "any"}, ["Oak", "PINE", "OAK"]),
        ({"town": "Hartford", "status": "closed"}, ["OAK"]),
        ({"town": "Hartford", "state": "ny"}, ["PINE"]),
        ({"town": "norwalk"}, ["M&T", "MT."]),
        ({"town": "Norwalk", "state": "CT", "zip_code": "06850"}, ["M&T"]),
        ({"zip_code": "06107"}, ["O'BRIEN"]),
        ({"industry": "restaurants"}, ["PINE"]),
        ({"industry": "7225"}, ["Oak", "PINE"]),
        ({"industry": "621111"}, ["O'BRIEN"]),
        ({"industry": ["bakery", "6211"]}, ["Oak", "O'BRIEN"]),
        ({"registered_to": "2020-02-02"}, ["M&T", "MT."]),
        ({"registered_to": "2019-01-01", "status": "any"}, ["OAK"]),  # Two have no known date.
        ({"registered_to": "2019-01-01", "status": "closed"}, ["OAK"]),
        ({"owned_by": "woman"}, ["Oak", "O'BRIEN"]),
        ({"owned_by": ["woman", "veteran"]}, ["O'BRIEN"]),
        ({"formed_in": "elsewhere"}, ["PINE"]),
        ({"formed_in": "connecticut", "town": "Hartford"}, ["Oak"]),
        ({"has_email": True}, ["Oak"]),
        ({"has_email": False, "town": "Hartford"}, ["PINE"]),
        ({"registered_from": "2026-11-15"}, ["Oak", "O'BRIEN"]),
        ({"registered_from": "2026-10-01", "registered_to": "2026-11-15"}, ["O'BRIEN", "PINE"]),
    ],
)
async def test_filters(portal, options, expected):
    assert await names(portal, **options) == expected


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("OBrien Healthcare", ["O'BRIEN"]),
        ("o brien health-care partners llc", ["O'BRIEN"]),
        ("The Bakery of Oak Street, Inc", ["Oak"]),
        ("Óak", ["Oak", "OAK"]),
        ("M and T Sample", ["M&T"]),
        ("m & t", ["M&T", "MT."]),
        ("Mount Elm", ["MT."]),
        ("Service Corporation", ["MT."]),
        ("Corporation Service Company", ["MT."]),
        ("Hard", ["OAK"]),
        ("Ware", []),
        ("Partners", ["O'BRIEN"]),
        ("maple", ["Oak", "OAK"]),
    ],
)
async def test_names_match_however_they_are_spelled(portal, typed, expected):
    assert await names(portal, name=typed, status="any") == expected


async def test_a_former_name_is_shown_and_still_obeys_the_filters(portal):
    result = await ask(portal, SEARCH, name="Maple")
    assert [row["former_name_that_fits"] for row in result.data["businesses"]] == [
        "Maple Avenue Bread LLC"
    ]
    assert result.data["total"] == 1
    assert "https://data.ct.gov/d/enwv-52we" in result.source_urls


async def test_a_current_name_that_fits_is_not_called_former(portal):
    # The word is in the old and the new name of the bakery.
    rows = (await ask(portal, SEARCH, name="LLC", town="Hartford")).data["businesses"]
    assert [row["name"] for row in rows] == ["Oak Street Bakery LLC"]
    assert "former_name_that_fits" not in rows[0]


def test_letters_joined_by_an_ampersand_are_one_word():
    wanted = module._Wanted("at & t", person=False)
    assert wanted.rank("AT&T SAMPLE CORP.") == wanted.rank("ATT Sample LLC") == 2
    assert wanted.rank("Tess T. Example Attorney at Law LLC") is None


async def test_name_pages_and_the_row_ceiling(portal, monkeypatch):
    second = await ask(portal, SEARCH, name="Oak", status="any", limit=1, offset=1)
    assert [row["name"] for row in second.data["businesses"]] == [
        "OAK HARDWARE LIMITED PARTNERSHIP"
    ]
    assert second.data["total"] == 2 and second.page.next_cursor is None
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    cut = await ask(portal, SEARCH, name="Oak", status="any", limit=1)
    assert cut.data["total"] is None and "Only the first 1 were checked" in cut.data["note"]


async def test_too_many_former_names_are_reported(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_OLD_NAMES", 1)
    result = await ask(portal, SEARCH, name="maple", status="any")
    assert result.data["total"] == 0
    assert "2 former names also fit" in result.data["note"]


async def test_details_add_principals_and_agents(portal):
    options = {"include_details": True, "include_home_addresses": True}
    result = await ask(portal, SEARCH, name="Oak Street", **options)
    (row,) = result.data["businesses"]
    assert row["principals"] == [
        {
            "name": "Jane Q Sample",
            "party_type": "person",
            "business_address": "1 Example St, Hartford, CT, 06103",
            "home_address": "4 Home Ln, West Hartford, CT, 06107",
            "home_address_label": "This is published as a home address.",
        },
        {
            "name": "Pat O'Brien",
            "party_type": "person",
            "business_address": "1 Example St, Hartford, CT, 06103",
            "home_address": "1 Example St, Hartford, CT, 06107",
            "home_address_label": "This is published as a home address.",
        },
    ]
    # The registry lists this agent twice.
    (agent,) = row["agents"]
    assert agent["phone"] == "8605550100" and "personal phone" in agent["phone_label"]
    assert agent["email_label"] == "This looks like a personal mailbox."


async def test_empty_search_says_why(portal):
    result = await ask(
        portal, SEARCH, town="Nowhere", industry="zeppelins", owned_by="lgbtqi", offset=5
    )
    note = result.data["note"]
    assert result.data["total"] == 0 and result.data["businesses"] == []
    for reason in ("past the last match", "Only active", "village", "NAICS code", "survey"):
        assert reason in note


async def test_get_joins_every_table(portal):
    result = await ask(portal, GET, business_id="US-CT.BER:0000001", filing_limit=2)
    row = result.data["business"]
    assert [p["name"] for p in row["principals"]] == ["Jane Q Sample", "Pat O'Brien"]
    assert len(row["agents"]) == 1
    assert row["name_changes"] == [
        {
            "old_name": "Maple Avenue Bread LLC",
            "new_name": "Oak Street Bakery LLC",
            "changed": "2026-12-05",
        }
    ]
    assert row["filings"] == [
        {
            "filing_number": "BF-2",
            "filed": "2026-12-20",
            "category": "Annual Report",
            "report_year": "2026",
            "filed_on_paper": True,
        },
        {
            "filing_number": "BF-1",
            "filed": "2026-12-01",
            "category": "Business Formation",
            "filed_on_paper": False,
        },
    ]
    assert row["filing_count"] == 3 and "Raise filing_limit" in result.data["note"]
    assert f"https://data.ct.gov/resource/ah3s-bes7.json?account={key(1)}" in result.source_urls
    every = await ask(portal, GET, business_id="1".zfill(4))
    oldest = every.data["business"]["filings"][-1]
    # A page count of zero means that nobody counted.
    assert oldest == {"filing_number": "OLD-1", "category": "Agent", "volume": 12}


async def test_get_by_key_missing_and_shared_ids(portal):
    found = await ask(portal, GET, business_id=key(6))
    assert "registered" not in found.data["business"]
    assert "no principal" in found.data["note"] and "no agent" in found.data["note"]
    with pytest.raises(ResourceNotFound, match="businesses.search"):
        await ask(portal, GET, business_id="9999999")
    with pytest.raises(InvalidOptions, match="registry_key"):
        await ask(portal, GET, business_id="0000000")


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("Sample, Jane", [1, 2]),
        ("jane x. sample", [1, 2]),
        ("Robert A Sample", []),
        ("Pat OBrien", [1]),
        ("Oak Street Holdings", [3]),
        ("Oak Street Hold", []),
    ],
)
async def test_people_match_on_whole_words(portal, typed, expected):
    result = await ask(portal, PEOPLE, name=typed)
    keys = [row["company"]["registry_key"] for row in result.data["principals"]]
    assert sorted(keys) == [key(number) for number in expected]
    assert result.data["total"] == len(expected)
    if not expected:
        assert "set role to agent" in result.data["note"]


async def test_principal_rows_and_labels(portal):
    result = await ask(portal, PEOPLE, name="Jane Sample", limit=1)
    (row,) = result.data["principals"]
    assert row["role"] == "principal" and row["company"]["business_id"] == "0000002"
    assert result.page.total == 2 and result.page.next_cursor == "1"
    first = (await ask(portal, PEOPLE, name="Jane Sample", town="West Hartford")).primitives[0]
    assert first.kind == "person" and first.affiliations == ["Oak Street Bakery LLC"]
    firm = await ask(portal, PEOPLE, name="Oak Street Holdings")
    assert firm.primitives[0].kind == "organization"
    assert firm.data["principals"][0]["home_address_abroad"] == "7 Sample Quay, Exampleton"
    assert firm.data["principals"][0]["home_address_label"]
    officer = (await ask(portal, PEOPLE, name="Jane Sample", town="Hartford")).data["principals"]
    assert officer[0]["designation"] == "Officer, Director"


async def test_a_home_that_is_also_the_office_says_so(portal):
    row = {"name__c": "Pat Sample", "firstname": "Pat", **home("1 Example St", "Hartford")}
    office = {c.replace("residence", "business"): v for c, v in row.items() if "residence" in c}
    facts = module._official({**row, **office})
    assert "also the business address" in facts["home_address_label"]
    company = {"id": key(1), "billingstreet": "1 Example St", "billingcity": "Hartford"}
    company |= {"billingstate": "CT", "billingpostalcode": "06107"}
    assert "home address" in module._business(company, [row])["address_label"]
    assert "address_label" not in module._business(company, [])


async def test_agents(portal):
    result = await ask(portal, PEOPLE, name="Sample Agent Service", role="agent", town="Norwalk")
    (row,) = result.data["principals"]
    assert row["party_type"] == "organization" and row["agent_business_id"] == "0000008"
    assert row["phone"] == "8605550199" and "phone_label" not in row
    assert result.source_urls[0] == "https://data.ct.gov/d/qh2m-n44y"
    # Two copies of one agent count once.
    assert (await ask(portal, PEOPLE, name="Jane Sample", role="agent")).data["total"] == 1


async def test_a_name_with_too_many_hits_asks_for_more(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    with pytest.raises(InvalidOptions, match="Add another word"):
        await ask(portal, PEOPLE, name="Sample")


async def lien_numbers(portal: Portal, **options: Any) -> list[str]:
    result = await ask(portal, LIENS, **options)
    assert result.data["total"] == len(result.data["liens"])
    return [row["lien_number"][-2:] for row in result.data["liens"]]


async def test_a_lien_gathers_its_filings_and_parties(portal):
    result = await ask(portal, LIENS, debtor="oak street bakery", lien_type="financing")
    (row,) = result.data["liens"]
    lender = "9 Lender Way, Dallas, TX, 75001"
    assert row == {
        "lien_number": "0000000010",
        "lien_type": "financing",
        "lien_type_code": "OFS",
        "status": "Active",
        "filed": "2026-03-01",
        "lapses": "2031-03-01",
        "debtors": [
            {
                "name": name,
                "party_type": "organization",
                "address": "1 Example St, Hartford, CT, 06103",
            }
            for name in ("OAK STREET BAKERY LLC", "Oak Street Two LLC")
        ],
        "debtor_count": 2,
        "secured_parties": [
            {
                "name": "Sample Tractor Credit Corporation",
                "party_type": "organization",
                "lender_type": "other",
                "address": lender,
            },
            {
                "name": "CORPORATION SERVICE COMPANY, AS REPRESENTATIVE",
                "party_type": "organization",
                "party_label": "This is a filing service. The real lender is not named here.",
                "lender_type": "agent",
                "address": lender,
            },
        ],
        "secured_party_count": 2,
        "filings": [
            {"filing_number": "0000000010", "document": "ORIG FIN STMT", "filed": "2026-03-01"},
            {"filing_number": "0000000015", "document": "AMENDMENT", "filed": "2026-06-01"},
        ],
        "filing_count": 2,
        "record_url": "https://data.ct.gov/resource/xfev-8smz.json?id_lien_flng_nbr=0000000010",
    }
    item = result.primitives[0]
    assert item.kind == "filing" and item.entity_name == "OAK STREET BAKERY LLC"
    assert item.period_end.date().isoformat() == "2031-03-01"
    assert "no loan amount" in result.data["note"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ["20", "10"]),
        ({"lien_number": "0010", "filed_to": "2026-03-01"}, ["10"]),
        ({"lien_number": "0010", "filed_from": "2026-03-02"}, []),
        ({"debtor_type": "any"}, ["20", "10", "30"]),
        ({"debtor_type": "person"}, ["30"]),
        ({"lien_type": ["federal_tax", "vessel"]}, ["20"]),
        ({"town": "E. Hartford"}, ["20"]),
        ({"filed_from": "2026-04-01"}, ["20"]),
        ({"filed_to": "2026-03-01"}, ["10"]),
        ({"lapses_from": "2026-01-01"}, ["10"]),
        ({"lapses_to": "2025-12-31", "debtor_type": "any"}, ["30"]),
        ({"lapses_to": "2031-03-01"}, ["10"]),
        # These two match only the later filing. The first filing sets the date.
        ({"secured_party": "Corporation Service Company"}, ["10"]),
        ({"secured_party": "Corporation Service", "filed_from": "2026-05-01"}, []),
        ({"secured_party": "Corporation Service", "filed_to": "2026-03-31"}, ["10"]),
        ({"debtor": "Oak Street", "secured_party": "IRS"}, ["20"]),
        ({"debtor": "Jane Sample", "debtor_type": "any"}, ["30"]),
        ({"debtor": "Jan Sample", "debtor_type": "any"}, []),
        ({"secured_party": "M & T Bank", "debtor_type": "any"}, ["30"]),
        ({"lien_number": "0030"}, ["30"]),
        ({"lien_number": "0000000015"}, ["10"]),
        ({"lender_type": "government"}, ["20"]),
        ({"lender_type": ["agent", "bank"]}, ["10"]),
        ({"lender_type": "bank", "debtor_type": "any"}, ["30"]),
        ({"lender_type": "other"}, ["10"]),
        ({"lender_type": "equipment"}, []),
        # Both spellings of a name match, with or without its comma and dots.
        ({"industry": "bakeries"}, ["20", "10"]),
        ({"industry": "311811", "lender_type": "agent"}, ["10"]),
    ],
)
async def test_lien_filters(portal, options, expected):
    assert await lien_numbers(portal, **options) == expected


async def test_liens_by_industry_name_their_limits(portal, monkeypatch):
    result = await ask(portal, LIENS, industry="bakeries", lender_type="agent")
    assert "active companies that report bakeries" in result.data["note"]
    assert "read from the lender's name" in result.data["note"]
    with pytest.raises(InvalidOptions, match="No active Connecticut company reports"):
        await ask(portal, LIENS, industry="shipbuilding")
    with pytest.raises(ValidationError, match="debtor_type"):
        await ask(portal, LIENS, industry="bakeries", debtor_type="person")
    monkeypatch.setattr(module, "_MAX_COMPANIES", 0)
    with pytest.raises(InvalidOptions, match="Add a town"):
        await ask(portal, LIENS, industry="bakeries")


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Example Equipment Finance, a division of Example Bank", "equipment"),
        ("First Bank of San Francisco", "bank"),
        ("Example Merchant Funding LLC", "advance_funder"),
        ("TOWN OF EXAMPLE TAX COLLECTOR", "government"),
        ("Example Holdings LLC", "other"),
    ],
)
def test_lender_kinds(name, kind):
    assert module._lender_kind(name) == kind


async def test_home_addresses_are_shown_only_when_asked(portal):
    hidden = (await ask(portal, SEARCH, include_details=True)).data["businesses"]
    shown = await ask(portal, SEARCH, include_details=True, include_home_addresses=True)
    people = [one for row in hidden for one in row["principals"] if one["party_type"] == "person"]
    assert not any("home_address" in one for one in people)
    assert any("include_home_addresses" in one.get("home_address_label", "") for one in people)
    assert any("home_address" in one for r in shown.data["businesses"] for one in r["principals"])


async def test_lien_labels_counts_and_pages(portal, monkeypatch):
    result = await ask(portal, LIENS, debtor_type="any", limit=1, offset=1)
    assert result.data["liens_by_type"] == {"financing": 2, "federal_tax": 1}
    assert result.data["total"] == 3 and result.page.next_cursor == "2"
    assert "private persons are left out" not in result.data["note"]
    old = (await ask(portal, LIENS, debtor_type="person")).data["liens"][0]
    assert old["lapse_label"] == "This lien is past its lapse date."
    assert old["debtors"][0]["name"] == "JANE Q SAMPLE JR"
    assert "may be a home" in old["debtors"][0]["address_label"]
    tax = (await ask(portal, LIENS, lien_type="federal_tax")).data["liens"][0]
    assert "lapses" not in tax and "no end date" in tax["lapse_label"]
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    cut = await ask(portal, LIENS, limit=1)
    assert cut.data["total"] is None and "liens_by_type" not in cut.data
    assert cut.page.next_cursor == "1" and "there is no total" in cut.data["note"]


async def test_no_lien_is_not_proof_of_no_debt(portal):
    result = await ask(portal, LIENS, debtor="Nobody Example")
    assert result.data["liens"] == [] and result.data["total"] == 0
    assert "does not prove" in result.data["note"]
    assert "private persons are left out" in result.data["note"]


async def test_the_token_is_sent_only_when_it_is_set(portal):
    await ask(portal, LIENS)
    assert all("x-app-token" not in request.headers for request in portal.requests)
    portal.requests.clear()
    await ask(portal, LIENS, token="sample-token")
    assert all(request.headers["x-app-token"] == "sample-token" for request in portal.requests)


async def test_portal_errors(monkeypatch):
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)

    def answer(status: int, **kwargs: Any):
        return lambda _: httpx.Response(status, **kwargs)

    slow = answer(429, headers={"Retry-After": "90"})
    with pytest.raises(UpstreamRateLimited, match="PERGAMON_SOCRATA_APP_TOKEN") as limited:
        await ask(slow, GET, business_id="0000001")
    assert limited.value.headers["Retry-After"] == "90"
    with pytest.raises(UpstreamRateLimited, match="rate-limited"):
        await ask(slow, GET, business_id="0000001", token="sample-token")
    with pytest.raises(UpstreamRejected, match="No such column"):
        await ask(answer(400, json={"message": "No such column"}), GET, business_id="0000001")
    with pytest.raises(UpstreamError):
        await ask(answer(500), GET, business_id="0000001")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"name": "and"}),
        (SEARCH, {"name": "!!"}),
        (SEARCH, {"town": "06103"}),
        (SEARCH, {"town": ", CT"}),
        (LIENS, {"town": "Springfield, MA 01103"}),
        (SEARCH, {"zip_code": "6103"}),
        (SEARCH, {"state": "Conn"}),
        (SEARCH, {"owned_by": "nobody"}),
        (SEARCH, {"registered_from": "2026-02-01", "registered_to": "2026-01-01"}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"colour": "red"}),
        (GET, {"business_id": "x' or 1=1"}),
        (PEOPLE, {}),
        (PEOPLE, {"name": "J"}),
        (LIENS, {"filed_from": "2026-02-01", "filed_to": "2026-01-01"}),
        (LIENS, {"lapses_from": "2026-02-01", "lapses_to": "2026-01-01"}),
        (LIENS, {"lien_number": "1' or '1"}),
        (LIENS, {"secured_party": "--"}),
    ],
)
async def test_bad_options_never_reach_the_portal(portal, capability, options):
    with pytest.raises(ValidationError):
        await ask(portal, capability, **options)
    assert portal.asked == []


async def test_filler_words_are_no_industry(portal):
    with pytest.raises(InvalidOptions, match="NAICS code"):
        await ask(portal, SEARCH, industry="of the")


async def test_a_town_can_carry_its_title_and_state(portal):
    assert await names(portal, town="Town of Norwalk, Conn.") == ["M&T", "MT."]


def firm(number: int, name: str, **over: Any) -> dict[str, Any]:
    return business(number, name, "2010-01-01", billingcity="Groton", **over)


async def found(portal: Portal, **options: Any) -> list[str]:
    result = await ask(portal, SEARCH, town="Groton", **options)
    return [row["name"] for row in result.data["businesses"]]


@pytest.mark.parametrize(
    "name",
    [
        "EXAMPLE HEATING & A/C MAINTENANCE, INC.",
        "A/Z EXAMPLE, LLC",
        "Example Servicing, LLC, f/k/a Sampleview Servicing, LLC",
        "EXAMPLE (K) (B) PLUMBING LLC",
        "R, S EXAMPLE LLC",
        "R AND D EXAMPLE CO",
        "Sam\ufffds Example LLC",
        "One two three four five six seven eight nine ten LLC",
    ],
)
async def test_a_published_name_finds_itself(portal, name):
    portal.add(module.BUSINESSES, firm(20, name), firm(21, "Other Trade LLC"))
    assert await found(portal, name=name) == [name]
    owed = {"debtor_nm_bus": "OTHER TRADE LLC", "sec_party_nm_bus": name}
    portal.add(module.LIENS, lien("0000000070", "0000000070", "2020-01-01", **owed))
    portal.add(module.LIENS, lien("0000000071", "0000000071", "2020-01-01", debtor_nm_bus=name))
    assert await lien_numbers(portal, secured_party=name) == ["70"]
    assert await lien_numbers(portal, debtor=name) == ["71"]


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        ("UHaul Sample", "U-HAUL SAMPLE CO."),
        ("U-Haul Sample", "UHAUL SAMPLE CO."),
        ("TSample Mobile", "T SAMPLE MOBILE LLC"),
        ("BigY Sample", "Big Y Sample LLC"),
        ("A1 Sample", "A-1 SAMPLE SERVICE, INC."),
        ("A-1 Sample", "A1 Sample LLC"),
        ("R&D Sample", "R AND D SAMPLE LLC"),
        ("XSample", "X-SAMPLES INTERNATIONAL CORP."),
        ("Sams Sample", "Sam\ufffds Sample LLC"),
    ],
)
async def test_a_single_letter_can_be_joined_in_a_company_name(portal, typed, name):
    portal.add(module.BUSINESSES, firm(20, name))
    assert await found(portal, name=typed) == [name]


async def test_joined_letters_do_not_start_a_longer_word(portal):
    portal.add(module.BUSINESSES, firm(20, "Big Yellow Sample LLC"))
    assert await found(portal, name="BigY Sample") == []


async def test_a_firm_that_is_a_principal_can_join_letters_and_a_person_cannot(portal):
    portal.add(module.PRINCIPALS, {"business_id": key(3), "name__c": "U-SAMPLE HOLDINGS, LLC"})
    portal.add(module.PRINCIPALS, person("business_id", 3, "Robert A", "Example"))
    assert (await ask(portal, PEOPLE, name="USample Holdings LLC")).data["total"] == 1
    assert (await ask(portal, PEOPLE, name="Roberta Example")).data["total"] == 0


async def test_the_nearest_name_comes_first(portal, monkeypatch):
    portal.add(
        module.BUSINESSES,
        firm(20, "ZEBRA INC.", date_registration=day("1990-01-01")),
        firm(21, "Zebra Lane LLC", date_registration=day("2026-05-05")),
        firm(22, "Zebra Lofts LLC", date_registration=day("2026-06-06")),
        firm(23, "Bad Zebra LLC", date_registration=day("2026-12-12")),
        firm(24, "The Zebra LLC", date_registration=day("2000-01-01")),
        firm(25, "New Example LLC", date_registration=day("2026-12-13")),
    )
    portal.add(module.NAMES, {"unique_key": key(25), "business_name_old": "ZEBRA, INC."})
    expected = [
        "ZEBRA INC.",
        "New Example LLC",
        "The Zebra LLC",
        "Zebra Lofts LLC",
        "Zebra Lane LLC",
        "Bad Zebra LLC",
    ]
    assert await found(portal, name="Zebra Inc") == expected
    assert await found(portal, name="Zebra Inc", limit=2, offset=1) == expected[1:3]
    note = (await ask(portal, SEARCH, name="Zebra")).data["note"]
    assert "nearest names come first" in note
    # A cut reply still holds the names that start as typed.
    monkeypatch.setattr(module, "_MAX_ROWS", 3)
    assert "ZEBRA INC." in await found(portal, name="Zebra Inc", limit=1)


async def test_liens_on_the_nearest_debtor_come_first(portal):
    for number, debtor in (("61", "ZEBRA INC."), ("62", "Bad Zebra LLC")):
        filed = "2020-01-01" if number == "61" else "2026-01-01"
        row = lien(f"00000000{number}", f"00000000{number}", filed, debtor_nm_bus=debtor)
        portal.add(module.LIENS, row)
    assert await lien_numbers(portal, debtor="Zebra") == ["61", "62"]
    note = (await ask(portal, LIENS, debtor="Zebra")).data["note"]
    assert "nearest debtor name come first" in note


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("car", ["Used Car Dealers (441120)", "Car Washes (811192)"]),
        ("cars", ["Used Car Dealers (441120)", "Car Washes (811192)"]),
        ("inn", ["Bed-and-Breakfast Inns (721191)"]),
        ("breakfast", ["Bed-and-Breakfast Inns (721191)"]),
        ("it", []),
        ("spa", []),
        ("care", ["Child Care Services (624410)"]),
        ("carpenter", ["Finish Carpentry Contractors (238350)"]),
        ("roofers", ["Roofing Contractors (238160)"]),
        ("tow", ["Motor Vehicle Towing (488410)"]),
        ("auto", ["General Automotive Repair (811111)"]),
        ("goods", ["Freight (except Used Goods) Trucking (484220)"]),
        ("glass", ["Glass and Glazing Contractors (238150)"]),
        ("cabinet makers", ["Wood Kitchen Cabinet and Countertop Manufacturing (337110)"]),
    ],
)
async def test_an_industry_word_is_a_whole_word(portal, typed, expected):
    titles = [
        "Used Car Dealers (441120)",
        "Car Washes (811192)",
        "Child Care Services (624410)",
        "Finish Carpentry Contractors (238350)",
        "Bed-and-Breakfast Inns (721191)",
        "Dinner Theaters (711110)",
        "Newspaper Publishers (513110)",
        "Real Estate Activities (531390)",
        "Roofing Contractors (238160)",
        "Motor Vehicle Towing (488410)",
        "General Automotive Repair (811111)",
        "Freight (except Used Goods) Trucking (484220)",
        "Glass and Glazing Contractors (238150)",
        "Wood Kitchen Cabinet and Countertop Manufacturing (337110)",
    ]
    rows = [firm(20 + i, f"{title} LLC", naics_code=title) for i, title in enumerate(titles)]
    portal.add(module.BUSINESSES, *rows)
    names_found = await found(portal, industry=typed)
    assert sorted(names_found) == sorted(f"{title} LLC" for title in expected)


@pytest.mark.parametrize(
    "town", ["Norwalk, CT 06850", "Norwalk CT 06850-0001", "norwalk 06850", "Norwalk, Connecticut"]
)
async def test_a_town_can_carry_its_zip_code(portal, town):
    assert await names(portal, town=town) == ["M&T", "MT."]


async def test_closed_means_a_company_that_ended(portal):
    ended = ("Forfeited", "Merged", "Converted Out")
    other = ("Reserved", "Recorded", "Registered", "Pending Merger", "Rejected", "Expired")
    rows = [firm(20 + i, status, status=status) for i, status in enumerate((*ended, *other))]
    portal.add(module.BUSINESSES, *rows)
    assert sorted(await found(portal, status="closed")) == sorted(ended)
    assert await found(portal, status="active") == []
    assert len(await found(portal, status="any")) == len(rows)


@pytest.mark.parametrize(
    ("status", "filings", "label"),
    [
        ("Released", [("RELEASE", "2026-05-05")], "A release was filed on 2026-05-05."),
        ("Active", [("RELEASE ORIG", "2020-03-11")], "A release was filed on 2020-03-11."),
        ("Active", [("TERMINATION", "2020-03-11")], "A termination was filed on 2020-03-11."),
        ("Active", [("WITHDRAW NOTICE", "2020-03-11")], "A withdrawal was filed on 2020-03-11."),
        ("Active", [("PARTIAL RELEASE", "2020-03-11")], "This lien has no end date."),
        (
            "Active",
            [("RELEASE", "2020-03-11"), ("REVOKE RELEASE", "2020-04-11")],
            "This lien has no end date.",
        ),
        ("Terminated", [("AMENDMENT", "2020-03-11")], "The state lists this lien as terminated."),
    ],
)
async def test_a_released_lien_does_not_look_open(portal, status, filings, label):
    tax = {
        "tx_lien_descript": "IRS",
        "lien_status": status,
        "dt_lapse": day("9999-12-31"),
        "debtor_nm_bus": "ZEBRA INC.",
    }
    portal.add(module.LIENS, lien("0000000080", "0000000080", "2018-01-01", **tax))
    for i, (document, filed) in enumerate(filings):
        row = lien("0000000080", f"000000008{i + 1}", filed, **tax, cd_flng_type=document)
        portal.add(module.LIENS, row)
    result = await ask(portal, LIENS, debtor="Zebra")
    assert result.data["liens"][0]["lapse_label"].startswith(label)
    assert label in result.primitives[0].summary
    assert "Status can stay Active after a release" in result.data["note"]


async def test_a_long_lien_shows_every_filing(portal):
    for i in range(60):
        row = lien("0000000090", f"{90 + i:010d}", f"20{10 + i // 12}-{i % 12 + 1:02d}-01")
        portal.add(module.LIENS, {**row, "debtor_nm_bus": f"Zebra {i} LLC"})
    (row,) = (await ask(portal, LIENS, lien_number="0090")).data["liens"]
    assert row["filing_count"] == len(row["filings"]) == len(row["debtors"]) == 60


async def test_a_company_that_joins_a_lien_later_is_found(portal):
    owner = {"debtor_nm_bus": None, "debtor_nm_first": "Zoe", "debtor_nm_last": "Example"}
    portal.add(module.LIENS, lien("0000000040", "0000000040", "2019-05-14", **owner))
    late = lien("0000000040", "0000000041", "2026-11-10", debtor_ad_city="Groton")
    portal.add(module.LIENS, late)
    assert await lien_numbers(portal, town="Groton", filed_to="2019-12-31") == ["40"]
    assert await lien_numbers(portal, town="Groton", filed_from="2020-01-01") == []


async def test_a_broad_lender_search_stays_small(portal):
    for i in range(400):
        first, later = f"1{i:09d}", f"2{i:09d}"
        portal.add(module.LIENS, lien(first, first, "2019-01-01"))
        row = lien(first, later, "2020-01-01", sec_party_nm_bus="Zebra Bank")
        portal.add(module.LIENS, row)
    result = await ask(portal, LIENS, secured_party="Bank", filed_to="2019-12-31", limit=5)
    assert result.data["total"] == 400 and len(portal.asked) == 2


async def test_an_offset_past_the_ceiling_says_so(portal, monkeypatch):
    monkeypatch.setattr(module, "_MAX_ROWS", 1)
    result = await ask(portal, LIENS, offset=5)
    assert result.data["liens"] == []
    assert result.data["note"].startswith("Only the first 1 rows can be paged.")


async def test_every_entry_of_a_principal_is_returned(portal):
    office = {"business_street_address_1": "77 Second Ave", "designation": "President"}
    portal.add(module.PRINCIPALS, person("business_id", 3, "Zoe", "Example"))
    portal.add(module.PRINCIPALS, person("business_id", 3, "Zoe", "Example"))
    portal.add(module.PRINCIPALS, person("business_id", 3, "ZOE", "EXAMPLE", **office))
    result = await ask(portal, PEOPLE, name="Zoe Example")
    (row,) = result.data["principals"]
    assert result.data["total"] == 1 and "other_entries" in result.data["note"]
    assert row["business_address"] == "3 Example St, Hartford, CT, 06103"
    (other,) = row["other_entries"]
    assert other["business_address"] == "77 Second Ave, Hartford, CT, 06103"
    assert other["designation"] == "President"


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {}),
        (SEARCH, {"name": "oak"}),
        (GET, {"business_id": key(1)}),
        (PEOPLE, {"name": "sample"}),
        (LIENS, {"debtor": "oak"}),
    ],
)
async def test_rows_of_another_table_are_not_an_empty_answer(capability, options):
    with pytest.raises(UpstreamError) as error:
        await ask(lambda _: httpx.Response(200, json=[{"other": "1"}]), capability, **options)
    assert not isinstance(error.value, ResourceNotFound)


@pytest.mark.parametrize(
    ("capability", "options"),
    [(SEARCH, {}), (SEARCH, {"name": "oak"}), (LIENS, {"debtor": "oak"})],
)
async def test_matches_without_their_details_are_not_an_empty_answer(portal, capability, options):
    def handler(request: httpx.Request) -> httpx.Response:
        whole_rows = re.match(r"select \*(?!,)", request.url.params["$query"])
        return httpx.Response(200, json=[]) if whole_rows else portal(request)

    with pytest.raises(UpstreamError, match="not evidence that nothing fits"):
        await ask(handler, capability, **options)


async def test_people_without_their_details_are_not_an_empty_answer(portal):
    def handler(request: httpx.Request) -> httpx.Response:
        whole_rows = request.url.params["$query"].startswith("select *,:id")
        return httpx.Response(200, json=[]) if whole_rows else portal(request)

    ((first, last),) = portal.db.execute(
        f"select firstname,lastname from \"{module.PRINCIPALS}\" where firstname != '' limit 1"
    )
    with pytest.raises(UpstreamError, match="not evidence that nothing fits"):
        await ask(handler, PEOPLE, name=f"{first} {last}")
