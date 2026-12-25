from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers import federal_suppliers
from pergamon.providers.federal_suppliers import (
    _amount_check,
    _company,
    _has_name,
    _split_state,
    build_adapters,
)

ROOT = "/api/v2/"
OAK = "00000000-0000-0000-0000-000000000001"
ELM = "00000000-0000-0000-0000-000000000002"
FIR = "00000000-0000-0000-0000-000000000003"
TYPES = {
    "contracts": {"A": "BPA Call", "D": "Definitive Contract"},
    "idvs": {"IDV_A": "GWAC", "IDV_E": "BPA"},
    "grants": {"04": "Project Grant", "F001": "Grant"},
    "loans": {"07": "Direct Loan"},
    "direct_payments": {"06": "Direct Payment"},
    "other_financial_assistance": {"09": "Insurance"},
}


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 24)


@pytest.fixture(autouse=True)
def fixed_day(monkeypatch):
    monkeypatch.setattr(federal_suppliers, "date", FixedDate)


def record(key, name, amount, uei="OAKSTREET001", level="C", duns="000000001"):
    return {
        "id": f"{key}-{level}",
        "name": name,
        "uei": uei,
        "duns": duns,
        "recipient_level": level,
        "amount": amount,
    }


def place(**over):
    return {
        "address_line1": "100 OAK ST",
        "address_line2": None,
        "address_line3": None,
        "city_name": "ARLINGTON",
        "county_name": "ARLINGTON",
        "state_code": "VA",
        "zip5": "22201",
        "zip4": "0001",
        "country_name": "UNITED STATES",
        "location_country_code": "USA",
        "congressional_code": "08",
        "foreign_province": None,
        "foreign_postal_code": None,
        **over,
    }


def profile(key, level, **over):
    return {
        "recipient_id": f"{key}-{level}",
        "name": "OAK STREET SYSTEMS, INC.",
        "uei": "OAKSTREET001",
        "duns": "000000001",
        "location": place(),
        "alternate_names": ["OAK STREET SYSTEMS, INC.", "ACORN SYSTEMS INC", "ACORN  SYSTEMS INC"],
        "business_types": ["category_business", "small_business"],
        "parents": [],
        "total_transaction_amount": 500.5,
        "total_transactions": 4,
        "total_face_value_loan_amount": 0,
        "total_face_value_loan_transactions": 0,
        **over,
    }


def year(value, amount):
    names = federal_suppliers._YEAR_COLUMNS.values()
    return {
        "time_period": {"fiscal_year": str(value)},
        "aggregated_amount": amount,
        **dict.fromkeys(names, 0),
        "Contract_Obligations": amount,
    }


def subaward(number="S-1", name="ELM STREET LLC", amount=1000.0, day="2026-05-01", **over):
    return {
        "Sub-Award ID": number,
        "Sub-Award Type": "sub-contract",
        "Sub-Awardee Name": name,
        "Sub-Recipient UEI": "ELMSTREET002",
        "sub_award_recipient_id": f"{ELM}-R",
        "Sub-Award Date": day,
        "Sub-Award Amount": amount,
        "Sub-Award Description": "NETWORK  SUPPORT",
        "Prime Recipient Name": "OAK STREET SYSTEMS, INC.",
        "Prime Award Recipient UEI": "OAKSTREET001",
        "prime_award_recipient_id": f"{OAK}-C",
        "Prime Award ID": "70AAAA26C0001",
        "prime_award_generated_internal_id": "CONT_AWD_70AAAA26C0001_7001_-NONE-_-NONE-",
        "Awarding Agency": "Department of Homeland Security",
        "Awarding Sub Agency": "U.S. Coast Guard",
        "Sub-Recipient Location": place(address_line1="5 ELM ST APT 2", city_name="RESTON"),
        "Sub-Award Primary Place of Performance": {"city_name": "NORFOLK", "state_code": "VA"},
        "NAICS": {"code": "541512", "description": "COMPUTER SYSTEMS DESIGN SERVICES"},
        "PSC": {"code": "DJ01", "description": "IT SECURITY"},
        "Assistance Listing": None,
        **over,
    }


def ranked(key, name, amount, uei="OAKSTREET001"):
    return {
        "recipient_id": key and f"{key}-C",
        "name": name,
        "uei": uei,
        "code": "000000001" if key else None,
        "amount": amount,
    }


class Site:
    """A small stand-in for the API that remembers what it was asked."""

    def __init__(self):
        self.asked = []
        self.names = []
        self.profiles = {}
        self.years = {}
        self.children = []
        self.agencies = [
            {"agency_name": "Department of Homeland Security", "abbreviation": "DHS"},
            {"agency_name": "Department of Defense", "abbreviation": "DOD"},
        ]
        self.offices = []
        self.subawards = []
        self.grouped = []
        self.awards = []
        self.ranking = []
        self.override = {}

    def bodies(self, path):
        return [body for asked, body, _ in self.asked if asked == path]

    def __call__(self, request):
        path = request.url.path.removeprefix(ROOT)
        assert request.url.host == "api.usaspending.gov"
        body = json.loads(request.content) if request.content else {}
        self.asked.append((path, body, dict(request.url.params)))
        if path in self.override:
            answer = self.override[path]
            return answer(body) if callable(answer) else answer
        return httpx.Response(200, json=self.answer(path, body, request))

    def answer(self, path, body, request):
        page, limit = body.get("page", 1), body.get("limit", 100)
        window = slice((page - 1) * limit, page * limit)
        filters = body.get("filters", {})
        if path == "awards/last_updated/":
            return {"last_updated": "12/23/2026"}
        if path == "references/award_types/":
            return TYPES
        if path == "references/toptier_agencies/":
            return {"results": self.agencies}
        if path == "autocomplete/awarding_agency/":
            word = body["search_text"].casefold()
            return {"results": [r for r in self.offices if word in json.dumps(r).casefold()]}
        if path == "recipient/":
            word = body["keyword"]
            hits = [r for r in self.names if word in (r["uei"], r["duns"]) or word in r["name"]]
            return {"page_metadata": {"total": len(hits)}, "results": hits[window]}
        if path.startswith("recipient/children/"):
            return self.children if request.url.params["year"] == "all" else self.children[:1]
        if path == "search/spending_over_time/":
            return {"results": self.years.get(filters["recipient_id"], []), "messages": ["Fine"]}
        if path == "search/spending_by_category/recipient/":
            rows = self.ranking
            more = len(rows) > page * limit
            return {"results": rows[window], "page_metadata": {"hasNext": more}}
        if path == "search/spending_by_subaward_grouped/":
            numbers = filters.get("award_ids")
            rows = [g for g in self.grouped if numbers is None or g["award_id"] in numbers]
            rows = rows if body["order"] == "desc" else rows[::-1]
            return {"results": rows[window]}
        subs = self.subawards
        if texts := filters.get("recipient_search_text"):
            names = ("Sub-Awardee Name", "Sub-Recipient UEI")
            subs = [s for s in subs if any(t in str(s[n]) for t in texts for n in names)]
        if numbers := filters.get("award_ids"):
            subs = [s for s in subs if s["Prime Award ID"] in numbers]
        if path == "search/spending_by_award_count/":
            return {"results": {"subcontracts": len(subs), "subgrants": 0}}
        assert path == "search/spending_by_award/", path
        if body.get("spending_level") != "subawards":
            wanted = filters["award_ids"]
            return {"results": [a for a in self.awards if a["Award ID"] in wanted]}
        subs = sorted(subs, key=lambda s: s[body["sort"]], reverse=body["order"] == "desc")
        return {"results": subs[window]}


@pytest.fixture
def site():
    return Site()


@pytest.fixture
async def ask(site, settings):
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]

    async def run(capability, **options):
        return await call_adapter(adapter, capability, options)

    yield run
    await http.close()


def notes(result):
    return " ".join(result.data["notes"])


# Names


@pytest.mark.parametrize(
    ("phrase", "name", "expected"),
    [
        ("Leidos Inc", "LEIDOS, INC.", True),
        ("leidos", "KALEIDOSCOPE LLC", False),
        ("Apple", "APPLETON PAPERS", False),
        ("L3 Harris", "L3HARRIS TECHNOLOGIES, INC.", True),
        ("Rolls Royce", "ROLLS-ROYCE CORPORATION", True),
        ("J.F. Taylor", "JF TAYLOR INC", True),
        ("AT&T Corp", "AT&T INC", True),
        ("Johnson and Johnson", "JOHNSON & JOHNSON", True),
        ("Lowes", "LOWE'S INC", True),
        ("The Boeing Company", "BOEING AEROSPACE", True),
    ],
)
def test_names_match_on_whole_words(phrase, name, expected):
    assert _has_name(phrase, name) is expected


@pytest.mark.parametrize(
    ("text", "phrases"),
    [
        ("The Boeing Company", {"BOEING"}),
        ("McKinsey and Company", {"MCKINSEY"}),
        ("Birch and Fir LLC", {"BIRCH & FIR", "BIRCH AND FIR"}),
        ("O\u2019Reilly", {"O'REILLY", "OREILLY"}),
        ("OReilly Media", {"O'REILLY MEDIA"}),
        ("Lowes", {"LOWES", "LOWE'S"}),
        ("L3 Harris", {"L3 HARRIS", "L3-HARRIS", "L3HARRIS"}),
        ("IBM", {"INTERNATIONAL BUSINESS MACHINES", "IBM"}),
        ("BI Incorporated", {"BI", "B.I.", "B. I.", "B I"}),
        ("B.I. Inc", {"BI", "B.I."}),
        ("AT&T Corp", {"AT&T", "AT & T"}),
        ("Harvard University", {"HARVARD COLLEGE", "HARVARD UNIVERSITY"}),
        ("https://www.example.org/about", {"EXAMPLE"}),
    ],
)
def test_spellings_that_are_searched(text, phrases):
    assert phrases <= set(_company(text).phrases)


def test_state_typed_after_a_name():
    assert _split_state("Oak Roofing, TX") == ("Oak Roofing", "TX")
    assert _split_state("Oak Roofing in west virginia") == ("Oak Roofing", "WV")
    assert _split_state("Oak Roofing or") is None


@pytest.mark.parametrize(
    ("amount", "number", "prime", "words"),
    [
        (5_700_001_359.0, "5700001359", 9e12, "Repeats the digits"),
        (1_234_567.0, "1234567", None, "Repeats the digits"),
        (1_234_567.0, "123-4567", None, None),
        (120_000.0, "12000-03", 9e12, None),
        (30_000.0, "22-0911-300-002600", 9e12, None),
        (5_000_000.0, "5000000", 9e12, None),
        (123_456.0, "123456", 9e12, None),
        (700_001_359.0, "PO-5700001359-R1", None, "Repeats the digits"),
        (2_000.0, "S-1", 1_500.5, "Higher than the whole prime award of $1,500.50"),
        (1_234.0, "1234", 9_999.0, None),
        (2_000.0, "S-1", 0.0, None),
        (2_000.0, "S-1", -5.0, None),
        (1_500.0, "S-1", 1_500.0, None),
        (None, "S-1", 5.0, None),
    ],
)
def test_amounts_with_typing_errors(amount, number, prime, words):
    found = _amount_check(amount, number, prime)
    assert found is None if words is None else words in found


def test_fiscal_year_starts_in_october():
    days = (date(2026, 9, 30), date(2026, 10, 1), date(2027, 1, 1))
    assert [federal_suppliers._fiscal_year(day) for day in days] == [2026, 2027, 2027]


# recipients.search


async def test_search_joins_both_records_of_a_company(site, ask):
    site.names = [
        record(ELM, "OAK STREET SYSTEMS HOLDINGS, INC.", 900.0, "OAKSTREET002", "P"),
        record(OAK, "OAK STREET SYSTEMS, INC.", 700.0),
        record(OAK, "OAK STREET SYSTEMS, INC.", 650.0, level="P"),
        record(FIR, "SOAK STREETS LLC", 5_000.0, "FIRSTREET003"),
    ]
    result = await ask("recipients.search", query="Oak Street Systems Inc.")
    first, second = result.data["recipients"]
    assert first["name"] == "OAK STREET SYSTEMS HOLDINGS, INC."
    assert second == {
        "id": OAK,
        "recipient_id": f"{OAK}-P",
        "name": "OAK STREET SYSTEMS, INC.",
        "uei": "OAKSTREET001",
        "duns": "000000001",
        "is_parent": True,
        "amount_last_12_months": 700.0,
        "amount_last_12_months_as_parent": 650.0,
        "link": f"https://www.usaspending.gov/recipient/{OAK}-P/latest",
    }
    assert result.data["total"] == result.data["count"] == 2
    assert result.data["data_updated"] == "2026-12-23"
    assert result.data["period"] == {"covers": "last 12 months"}
    assert "Dun & Bradstreet" in notes(result)
    assert [p.kind for p in result.primitives] == ["organization"] * 2
    assert {
        "keyword": "OAK STREET SYSTEMS",
        "award_type": "all",
        "limit": 1000,
        "page": 1,
        "sort": "amount",
        "order": "desc",
    } in site.bodies("recipient/")


async def test_search_reads_every_page_and_pages_through_the_answer(site, ask):
    site.names = [
        record(f"{n:08d}{OAK[8:]}", f"OAK {n:04d}", 5_000.0 - n, f"OAK{n:09d}")
        for n in range(1_203)
    ]
    seen = []
    for offset, cursor in ((1_000, "1100"), (1_100, "1200"), (1_200, None)):
        page = await ask("recipients.search", query="Oak", offset=offset, limit=100)
        seen += [row["name"] for row in page.data["recipients"]]
        assert page.page.next_cursor == cursor and page.page.total == 1_203
    assert seen == [f"OAK {n:04d}" for n in range(1_000, 1_203)]
    assert {body["page"] for body in site.bodies("recipient/")} == {1, 2}
    beyond = await ask("recipients.search", query="Oak", offset=5_000)
    assert beyond.data["count"] == 0 and "ends before this offset" in notes(beyond)


async def test_search_says_when_names_were_left_unread(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_NAMES_PER_PAGE", 1)
    monkeypatch.setattr(federal_suppliers, "_NAME_PAGES", 2)
    site.names = [record(f"{n:08d}{OAK[8:]}", f"OAK {n}", 9.0) for n in range(3)]
    result = await ask("recipients.search", query="Oak")
    assert result.data["count"] == 2 and result.data["total"] is None
    assert "Too many names" in notes(result)


async def test_search_by_uei_and_duns_ignores_letters_and_other_numbers(site, ask):
    site.names = [record(OAK, "OAK STREET", 5.0), record(ELM, "ELM 000000001", 9.0, "E", duns="2")]
    assert (await ask("recipients.search", query="oakstreet001")).data["total"] == 1
    assert (await ask("recipients.search", query="000000001")).data["total"] == 1
    assert site.bodies("recipient/")[0]["keyword"] == "OAKSTREET001"


async def test_search_in_a_state_uses_all_years(site, ask):
    site.ranking = [ranked(OAK, "OAK ROOFING LLC", 40.0), ranked(None, "OAK ROOFING", 3.0, None)]
    result = await ask(
        "recipients.search", query="Oak Roofing", state="texas", award_kind="contracts"
    )
    row = result.data["recipients"][0]
    assert row["amount_since_fiscal_year_2008"] == 40.0
    assert "amount_last_12_months" not in row and result.data["total"] == 1
    assert result.data["period"] == {"start": "2007-10-01", "end": "2026-12-24"}
    filters = site.bodies("search/spending_by_category/recipient/")[0]["filters"]
    assert filters == {
        "recipient_search_text": ["OAK ROOFING", "OAK-ROOFING", "OAKROOFING"],
        "recipient_locations": [{"country": "USA", "state": "TX"}],
        "time_period": [{"start_date": "2007-10-01", "end_date": "2026-12-24"}],
        "award_type_codes": ["A", "D", "IDV_A", "IDV_E"],
    }


async def test_search_takes_a_state_from_the_question(site, ask):
    site.ranking = [ranked(OAK, "OAK ROOFING LLC", 40.0)]
    result = await ask("recipients.search", query="Oak Roofing, TX")
    assert result.data["state"] == "TX" and result.data["count"] == 1
    assert "TX was used as the state" in notes(result)


async def test_search_falls_back_to_other_word_orders_and_joined_names(site, ask):
    site.names = [record(OAK, "BIRCH OAK HAMILTON INC", 5.0)]
    swapped = await ask("recipients.search", query="hamilton birch oak")
    assert swapped.data["count"] == 1 and "No exact match" in notes(swapped)
    joined = await ask("recipients.search", query="birchoak.com")
    assert joined.data["count"] == 1 and "no websites" in notes(joined)


async def test_search_without_a_match_gives_the_likely_reason(site, ask):
    result = await ask("recipients.search", query="Zebra Farm")
    assert result.data["recipients"] == [] and result.data["total"] == 0
    assert "only as a subcontractor" in notes(result)
    assert result.page.next_cursor is None


async def test_paid_companies_go_before_unpaid_ones(site, ask):
    site.names = [record(OAK, "OAK LLC", 0.0), record(ELM, "OAK FEDERAL LLC", 50.0, "ELMSTREET002")]
    result = await ask("recipients.search", query="Oak")
    assert [row["name"] for row in result.data["recipients"]] == ["OAK FEDERAL LLC", "OAK LLC"]


async def test_awards_with_and_without_a_parent_are_added_up(site, ask):
    site.names = [
        record(OAK, "OAK UNIVERSITY", 600.0, level="R"),
        record(ELM, "OAK UNIVERSITY PRESS", 620.0, "ELMSTREET002"),
        record(OAK, "OAK UNIVERSITY", 50.25),
        record(OAK, "OAK UNIVERSITY", 40.0, level="P"),
        record(FIR, "OAK UNIVERSITY CLINIC", None, "FIRSTREET003"),
    ]
    rows = (await ask("recipients.search", query="Oak University Inc")).data["recipients"]
    amounts = {row["name"]: row["amount_last_12_months"] for row in rows}
    assert amounts == {
        "OAK UNIVERSITY": 650.25,
        "OAK UNIVERSITY PRESS": 620.0,
        "OAK UNIVERSITY CLINIC": None,
    }
    assert rows[0]["amount_last_12_months_as_parent"] == 40.0


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("Oak University Elm Hills", "OAK UNIVERSITY, ELM HILLS"),
        ("QX Birch", "Q. X. BIRCH, INC."),
        ("Q.X. Birch", "Q. X. BIRCH, INC."),
        ("Birch Inc Federal", "BIRCH, INC. - FEDERAL"),
        ("QX", "Q.X. INCORPORATED"),
    ],
)
async def test_other_punctuation_is_found_beside_an_unpaid_exact_name(site, ask, query, name):
    site.names = [
        record(OAK, name, 900.0),
        record(ELM, query.upper(), 0.0, "ELMSTREET002"),
    ]
    result = await ask("recipients.search", query=query)
    assert [row["name"] for row in result.data["recipients"]] == [name, query.upper()]
    assert result.data["total"] == 2


async def test_a_list_of_unpaid_names_is_not_read_by_amount(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_NAMES_PER_PAGE", 2)
    site.names = [record(f"{n:08d}{OAK[8:]}", f"OAK {n}", 0.0) for n in range(5)]

    def listing(body):
        first = 2 * (body["page"] - 1)
        rows = site.names[first : first + 2]
        if body["sort"] == "amount" and body["page"] > 1:
            rows = site.names[:2]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"total": 5}})

    site.override["recipient/"] = listing
    result = await ask("recipients.search", query="Oak")
    assert result.data["count"] == result.data["total"] == 5
    monkeypatch.setattr(federal_suppliers, "_NAME_PAGES", 2)
    cut = await ask("recipients.search", query="Oak", award_kind="loans")
    assert cut.data["count"] == 2 and cut.data["total"] is None


async def test_a_whole_list_by_name_is_read_by_date(site, ask):
    site.subawards = [
        subaward("S-1", "ELM TWO LLC", day="2026-05-02"),
        subaward("S-2", "ELM ONE LLC"),
        subaward("S-3", "ELM THREE LLC", day="2026-05-03"),
    ]
    result = await ask("subawards.search", recipient="Elm", sort="recipient", order="asc")
    assert [row["subaward_number"] for row in result.data["subawards"]] == ["S-2", "S-3", "S-1"]
    assert site.bodies("search/spending_by_award/")[0]["sort"] == "Sub-Award Date"
    await ask("subawards.search", recipient="ELMSTREET002", sort="recipient", limit=1)
    sorts = [b["sort"] for b in site.bodies("search/spending_by_award/") if "spending_level" in b]
    assert sorts[-1] == "Sub-Awardee Name"


async def test_only_the_rarest_word_is_read_to_the_end(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_NAMES_PER_PAGE", 2)
    monkeypatch.setattr(federal_suppliers, "_NAME_PAGES", 2)
    site.names = [record(OAK, "BIRCH, UNIVERSITY", 0.0)]
    site.names += [record(f"{n:08d}{ELM[8:]}", f"UNIVERSITY {n}", 9.0) for n in range(5)]
    result = await ask("recipients.search", query="University Birch")
    assert result.data["count"] == 1 and result.data["total"] == 1
    pages = [b["page"] for b in site.bodies("recipient/") if b["keyword"] == "UNIVERSITY"]
    assert pages == [1]


async def test_unread_names_without_money_are_told_apart(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_NAMES_PER_PAGE", 1)
    monkeypatch.setattr(federal_suppliers, "_NAME_PAGES", 2)
    site.names = [record(f"{n:08d}{OAK[8:]}", "OAK BIRCH", 9.0 * (n < 1)) for n in range(3)]
    result = await ask("recipients.search", query="Oak Birch")
    assert result.data["total"] is None
    assert "some with no award in this period may be missing" in notes(result)


async def test_paid_names_that_hold_the_name_go_before_unpaid_exact_ones(site, ask):
    site.names = [
        record(OAK, "REGENTS OF THE UNIVERSITY OF OAK", 900.0),
        record(ELM, "UNIVERSITY OF OAK", 0.0, "ELMSTREET002"),
    ]
    first, second = (await ask("recipients.search", query="University of Oak")).data["recipients"]
    assert first["name"].startswith("REGENTS") and second["name"] == "UNIVERSITY OF OAK"


async def test_names_that_only_got_nothing_are_explained(site, ask):
    site.names = [record(ELM, "OAK UNIVERSITY", 0.0)]
    result = await ask("recipients.search", query="Oak University")
    assert "another registered name" in notes(result)
    site.names.append(record(OAK, "UNIVERSITY SYSTEM OF OAK", 5.0))
    near = await ask("recipients.search", query="Oak University", award_kind="grants")
    assert near.data["recipients"][0]["name"] == "UNIVERSITY SYSTEM OF OAK"
    assert "No company with exactly this name got money" in notes(near)


async def test_an_empty_kind_names_the_kinds_that_exist(site, ask):
    def listing(body):
        rows = [record(OAK, "OAK LLC", 9.0)] if body["award_type"] in ("contracts", "all") else []
        return httpx.Response(200, json={"results": rows, "page_metadata": {"total": len(rows)}})

    site.override["recipient/"] = listing
    result = await ask("recipients.search", query="Oak", award_kind="other")
    assert result.data["count"] == 0
    assert "no awards of the kind other. It holds contracts. Leave out award_kind" in notes(result)
    assert "has no recipient named" not in notes(result)
    sent = {body["award_type"] for body in site.bodies("recipient/")}
    assert {"other_financial_assistance", "contracts", "grants"} <= sent
    nothing = await ask("recipients.search", query="Zebra", award_kind="grants")
    assert "has no recipient named Zebra" in notes(nothing)


# recipients.get


def company(site):
    site.names = [
        record(OAK, "OAK STREET SYSTEMS, INC.", 9.0, level="P"),
        record(OAK, "OAK STREET SYSTEMS, INC.", 8.0),
        record(FIR, "OAK STREET SYSTEMS", 1.0),
    ]
    site.profiles = {
        f"{OAK}-P": profile(OAK, "P", total_transaction_amount=9.0),
        f"{OAK}-C": profile(
            OAK,
            "C",
            parents=[
                {
                    "parent_id": f"{ELM}-P",
                    "parent_name": "ELM HOLDINGS",
                    "parent_uei": "ELMSTREET002",
                    "parent_duns": None,
                }
            ],
        ),
    }
    missing = httpx.Response(400, json={"detail": "Recipient ID not found: x"})
    for key in (OAK, FIR):
        for level in "PCR":
            page = site.profiles.get(f"{key}-{level}")
            site.override[f"recipient/{key}-{level}/"] = (
                httpx.Response(200, json=page) if page else missing
            )
    site.years = {
        f"{OAK}-C": [year(2024, 10.004), year(2025, 20.0)],
        f"{OAK}-P": [year(2025, 25.0)],
    }
    site.children = [
        {
            "recipient_id": f"{n:08d}{OAK[8:]}-C",
            "name": f"OAK UNIT {n}",
            "uei": f"UNIT{n:08d}",
            "duns": None,
            "amount": 100.0 - n,
            "state_province": "VA",
        }
        for n in range(3)
    ]


async def test_get_returns_the_whole_company(site, ask):
    company(site)
    result = await ask("recipients.get", uei="oakstreet001", limit=2)
    shown = result.data["recipient"]
    assert shown["other_names"] == ["ACORN SYSTEMS INC"]
    assert shown["business_types"] == ["category_business", "small_business"]
    assert shown["is_parent"] is True and shown["duns"] == "000000001"
    assert shown["address"] == {
        "street": "100 OAK ST",
        "city": "ARLINGTON",
        "county": "ARLINGTON",
        "state": "VA",
        "zip": "22201-0001",
        "foreign_province": None,
        "foreign_postal_code": None,
        "country": "UNITED STATES",
        "country_code": "USA",
        "congressional_district": "08",
        "label": None,
    }
    assert shown["parent_companies"] == [
        {
            "recipient_id": f"{ELM}-P",
            "name": "ELM HOLDINGS",
            "uei": "ELMSTREET002",
            "duns": None,
            "link": f"https://www.usaspending.gov/recipient/{ELM}-P/latest",
        }
    ]
    assert shown["own_last_12_months"]["amount"] == 500.5
    assert shown["as_parent_last_12_months"]["amount"] == 9.0
    latest, before = result.data["fiscal_years"]
    assert (latest["fiscal_year"], latest["start"], latest["end"]) == (
        2025,
        "2024-10-01",
        "2025-09-30",
    )
    assert latest["own"]["total"] == 20.0 and latest["as_parent"]["total"] == 25.0
    assert before["own"]["total"] == 10.0 and before["as_parent"] is None
    assert result.data["other_records"] == [FIR]
    asked = site.bodies("search/spending_over_time/")
    assert [body["filters"]["recipient_id"] for body in asked] == [f"{OAK}-C", f"{OAK}-P"]
    assert {json.dumps(body["filters"]["time_period"]) for body in asked} == {
        json.dumps([{"start_date": "2007-10-01", "end_date": "2026-12-24"}])
    }
    assert "many grants name no parent" in notes(result)
    assert result.primitives[0].headquarters == "ARLINGTON, VA"


async def test_get_pages_through_child_companies(site, ask):
    company(site)
    first = await ask("recipients.get", uei="OAKSTREET001", limit=2)
    assert first.data["total"] == 3 and first.page.next_cursor == "2"
    child = first.data["child_companies"][0]
    assert child["amount_last_12_months"] == child["amount_since_fiscal_year_2008"] == 100.0
    assert first.data["child_companies"][1]["amount_last_12_months"] is None
    last = await ask("recipients.get", recipient_id=f"{OAK}-C", limit=2, offset=2)
    assert last.data["count"] == 1 and last.page.next_cursor is None


async def test_get_marks_the_company_among_its_children(site, ask):
    company(site)
    result = await ask("recipients.get", uei="OAKSTREET001")
    assert [row["is_self"] for row in result.data["child_companies"]] == [True, False, False]
    assert "marked is_self" in notes(result)


async def test_children_paid_lately_go_first(site, ask):
    company(site)
    unit = site.children[2] | {"amount": 7.0}

    def children(body):
        latest = site.asked[-1][2]["year"] == "latest"
        return httpx.Response(200, json=[unit] if latest else site.children)

    site.override["recipient/children/OAKSTREET001/"] = children
    rows = (await ask("recipients.get", uei="OAKSTREET001")).data["child_companies"]
    assert [row["name"] for row in rows] == ["OAK UNIT 2", "OAK UNIT 0", "OAK UNIT 1"]


async def test_get_labels_a_person(site, ask):
    company(site)
    page = profile(OAK, "R", business_types=["sole_proprietorship"])
    for level in "PC":
        site.override[f"recipient/{OAK}-{level}/"] = httpx.Response(
            400, json={"detail": "Recipient ID not found"}
        )
    site.override[f"recipient/{OAK}-R/"] = httpx.Response(200, json=page)
    result = await ask("recipients.get", recipient_id=OAK)
    assert result.data["recipient"]["address"]["label"] == "May be a home address"
    assert result.data["recipient"]["address"]["street"] == "100 OAK ST"
    assert result.data["child_companies"] == []


async def test_get_reports_an_unknown_company(site, ask):
    with pytest.raises(ResourceNotFound, match="no recipient with"):
        await ask("recipients.get", uei="ZZZZZZZZZ999")


# subawards.search


async def test_subaward_row_is_complete(site, ask):
    site.subawards = [subaward(amount=5_000.0)]
    site.awards = [
        {
            "Award ID": "70AAAA26C0001",
            "Award Amount": 4_000.0,
            "Description": "CUTTER  NETWORK",
            "Start Date": "2026-01-01",
            "End Date": "2027-01-01",
            "generated_internal_id": "CONT_AWD_70AAAA26C0001_7001_-NONE-_-NONE-",
        }
    ]
    result = await ask("subawards.search", recipient="Elm Street", agency="DHS")
    row = result.data["subawards"][0]
    assert row["recipient"] == "ELM STREET LLC" and row["description"] == "NETWORK SUPPORT"
    assert row["amount"] == 5_000.0 and row["prime_award_amount"] == 4_000.0
    assert row["amount_check"].startswith("Higher than the whole prime award of $4,000")
    assert row["fiscal_year"] == 2026 and row["subaward_date"] == "2026-05-01"
    assert row["recipient_address"]["label"] == "May be a home address"
    assert row["recipient_address"]["street"] == "5 ELM ST APT 2"
    assert row["work_place"]["city"] == "NORFOLK" and row["work_place"]["zip"] is None
    assert row["naics"] == "541512" and row["product_name"] == "IT SECURITY"
    assert row["assistance_listing"] is None and row["prime_matched_by"] is None
    assert row["prime_award_description"] == "CUTTER NETWORK"
    assert row["link"] == (
        "https://www.usaspending.gov/award/CONT_AWD_70AAAA26C0001_7001_-NONE-_-NONE-/"
    )
    assert "1 amounts here look wrong" in notes(result)
    award = result.primitives[0]
    assert award.kind == "award" and award.amount == 5_000.0
    assert award.recipient_location == "RESTON, VA"
    lookups = [b for b in site.bodies("search/spending_by_award/") if "spending_level" not in b]
    assert lookups[0]["filters"] == {
        "award_type_codes": ["A", "D"],
        "award_ids": ["70AAAA26C0001"],
    }


async def test_every_subaward_filter_is_sent(site, ask):
    site.subawards = [subaward()]
    await ask(
        "subawards.search",
        recipient="ELMSTREET002",
        agency="DHS",
        agency_role="funding",
        keyword="cyber",
        naics="5415",
        product_code="dj",
        state="Virginia",
        work_state="MD",
        start_date="2025-01-01",
        end_date="2026-06-30",
        min_amount=10,
        max_amount=20,
        award_kind="grants",
        sort="amount",
        order="asc",
    )
    body = next(b for b in site.bodies("search/spending_by_award/") if "spending_level" in b)
    assert (body["sort"], body["order"]) == ("Sub-Award Amount", "asc")
    assert body["filters"] == {
        "recipient_search_text": ["ELMSTREET002"],
        "award_type_codes": ["04", "F001"],
        "time_period": [{"start_date": "2025-01-01", "end_date": "2026-06-30"}],
        "agencies": [
            {"type": "funding", "tier": "toptier", "name": "Department of Homeland Security"}
        ],
        "keywords": ["cyber"],
        "naics_codes": ["5415"],
        "psc_codes": ["DJ"],
        "recipient_locations": [{"country": "USA", "state": "VA"}],
        "place_of_performance_locations": [{"country": "USA", "state": "MD"}],
        "award_amounts": [{"lower_bound": 10, "upper_bound": 20}],
    }


async def test_subawards_page_to_the_end(site, ask):
    site.subawards = [subaward(f"S-{n:03d}", amount=1_000.0 - n) for n in range(205)]
    seen = []
    for offset, cursor in ((0, "90"), (90, "180"), (180, None)):
        page = await ask("subawards.search", sort="amount", offset=offset, limit=90)
        seen += [row["subaward_number"] for row in page.data["subawards"]]
        assert page.page.next_cursor == cursor and page.page.total == 205
    assert seen == [f"S-{n:03d}" for n in range(205)]
    beyond = await ask("subawards.search", sort="amount", offset=300)
    assert beyond.data["count"] == 0 and "may end before this offset" in notes(beyond)


async def test_rows_past_the_publishers_window_are_refused(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_WINDOW", 100)
    site.subawards = [subaward()] * 200
    with pytest.raises(InvalidOptions, match="only the first 100 rows"):
        await ask("subawards.search", offset=95, limit=10)


async def test_part_of_a_word_is_not_a_company(site, ask):
    site.subawards = [subaward("S-1", "ELM LLC"), subaward("S-2", "HELMSMAN LLC")]
    result = await ask("subawards.search", recipient="Elm")
    assert [row["recipient"] for row in result.data["subawards"]] == ["ELM LLC"]
    assert result.data["total"] == 1


async def test_a_long_list_with_dropped_names_has_no_exact_total(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_READ_ALL", 2)
    site.subawards = [
        subaward("S-1", "ELM LLC", 9.0),
        subaward("S-2", "HELM LLC", 8.0),
        subaward("S-3", "ELM INC", 7.0),
    ]
    result = await ask("subawards.search", recipient="Elm", sort="amount", limit=2)
    assert result.data["count"] == 1 and result.page.next_cursor == "2"
    assert result.data["total"] is None and result.data["total_at_most"] == 3
    assert "exact total is unknown" in notes(result)
    last = await ask("subawards.search", recipient="Elm", sort="amount", limit=2, offset=2)
    assert last.data["count"] == 1 and last.page.next_cursor is None


def grouped(number, key=None, count=1):
    key = key or f"CONT_AWD_{number}_7001_-NONE-_-NONE-"
    return {"award_id": number, "subaward_count": count, "award_generated_internal_id": key}


async def test_prime_is_searched_through_its_awards(site, ask):
    mine = "CONT_AWD_70AAAA26C0001_7001_-NONE-_-NONE-"
    site.grouped = [
        grouped("70AAAA26C0001", mine),
        grouped("0001", "CONT_AWD_0001_7001_X_7001"),
        grouped("70AAAA26C0009", count=0),
    ]
    site.subawards = [
        subaward("S-1"),
        subaward("S-2", prime_award_generated_internal_id="CONT_AWD_OTHER"),
        subaward("S-3", **{"Prime Recipient Name": "SOAK STREETS LLC"}),
        subaward("S-4", **{"Prime Recipient Name": "FIR FEDERAL LLC"}),
    ]
    result = await ask(
        "subawards.search", prime="Oak Street", start_date="2026-01-01", agency="DHS"
    )
    rows = {row["subaward_number"]: row["prime_matched_by"] for row in result.data["subawards"]}
    assert rows == {"S-1": "name", "S-4": "parent company"}
    assert "Primes marked parent company" in notes(result)
    assert "1 older awards have numbers too short to search by, such as 0001" in notes(result)
    listing = site.bodies("search/spending_by_subaward_grouped/")[0]
    assert listing["filters"]["recipient_search_text"][0] == "OAK STREET"
    assert listing["filters"]["time_period"][0]["start_date"] == "2024-01-02"
    assert listing["filters"]["agencies"][0]["name"] == "Department of Homeland Security"
    asked = site.bodies("search/spending_by_award/")[0]["filters"]
    assert asked["award_ids"] == ["70AAAA26C0001"]
    assert "recipient_search_text" not in asked


async def test_prime_with_many_awards_is_read_in_parts_and_sorted(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_IDS_PER_SEARCH", 2)
    monkeypatch.setattr(federal_suppliers, "_READ_ALL", 6)
    monkeypatch.setattr(federal_suppliers, "_PAGE", 5)
    monkeypatch.setattr(federal_suppliers, "_PRIME_PAGES", 1)
    keys = [f"CONT_AWD_70AAAA26C000{n}_7001_-NONE-_-NONE-" for n in range(6)]
    site.grouped = [grouped(f"70AAAA26C000{n}", keys[n]) for n in range(6)]
    rows = [
        subaward(f"S-{n}", amount=float(n), prime_award_generated_internal_id=keys[n])
        for n in range(6)
    ]

    def listing(body):
        if "spending_level" not in body:
            return httpx.Response(200, json={"results": []})
        mine = [r for n, r in enumerate(rows) if f"70AAAA26C000{n}" in body["filters"]["award_ids"]]
        return httpx.Response(200, json={"results": mine[::-1]})

    def count(body):
        size = len(body["filters"].get("award_ids", rows))
        return httpx.Response(200, json={"results": {"subcontracts": size, "subgrants": 0}})

    site.override["search/spending_by_award/"] = listing
    site.override["search/spending_by_award_count/"] = count
    result = await ask("subawards.search", prime="OAKSTREET001", sort="amount", limit=4)
    assert [row["amount"] for row in result.data["subawards"]] == [5.0, 4.0, 3.0, 2.0]
    assert result.data["total"] is None and result.page.next_cursor == "4"
    assert result.page.total is None
    assert "more than 5 awards with subawards" in notes(result)
    sizes = [
        len(body["filters"]["award_ids"])
        for body in site.bodies("search/spending_by_award/")
        if "spending_level" in body
    ]
    assert sizes == [2, 2, 2]
    monkeypatch.setattr(federal_suppliers, "_READ_ALL", 5)
    with pytest.raises(InvalidOptions, match="too many subawards"):
        await ask("subawards.search", prime="OAKSTREET001", offset=4, limit=4)


async def test_prime_and_recipient_need_no_list_of_the_primes_awards(site, ask):
    old, child, other = "CONT_AWD_0001_7001_X_7001", "CONT_AWD_CHILD", "CONT_AWD_OTHER"
    prime = "Prime Recipient Name"

    def sub(number, award, key, holder="OAK STREET SYSTEMS, INC."):
        return subaward(
            number,
            **{"Prime Award ID": award, "prime_award_generated_internal_id": key, prime: holder},
        )

    site.subawards = [
        sub("S-1", "0001", old),
        sub("S-2", "70AAAA26C0002", child, "FIR FEDERAL LLC"),
        sub("S-3", "70AAAA26C0003", other, "BIRCH LLC"),
        sub("S-4", "70AAAA26C0004", "CONT_AWD_4"),
    ]
    site.grouped = [grouped("70AAAA26C0002", child), grouped("70AAAA26C0008", "CONT_AWD_8")]
    result = await ask("subawards.search", recipient="Elm Street", prime="Oak Street")
    rows = {row["subaward_number"]: row["prime_matched_by"] for row in result.data["subawards"]}
    assert rows == {"S-1": "name", "S-2": "parent company", "S-4": "name"}
    assert result.data["total"] == result.page.total == 3
    listing = site.bodies("search/spending_by_subaward_grouped/")[0]["filters"]
    assert listing["award_ids"] == ["70AAAA26C0002", "70AAAA26C0003"]
    assert listing["time_period"][0]["start_date"] == "2007-10-01"


async def test_a_long_recipient_list_is_searched_through_the_primes_awards(site, ask, monkeypatch):
    monkeypatch.setattr(federal_suppliers, "_READ_PAIR", 1)
    key = "CONT_AWD_70AAAA26C0001_7001_-NONE-_-NONE-"
    site.grouped = [grouped("70AAAA26C0001", key), grouped("0001", "CONT_AWD_0001")]
    site.subawards = [subaward("S-1"), subaward("S-2")]
    result = await ask("subawards.search", recipient="ELMSTREET002", prime="Oak Street")
    assert result.data["count"] == 2 and "too short to search by" in notes(result)
    assert result.data["total"] is None and result.data["total_at_most"] is None
    assert result.page.total is None


async def test_a_subcontractor_is_found_under_its_registered_spelling(site, ask, monkeypatch):
    site.names = [record(OAK, "THE UNIVERSITY OF OAK, ELM HILLS", 9.0)]
    site.subawards = [
        subaward("S-1", "UNIVERSITY OF OAK ELM HILLS"),
        subaward("S-2", "UNIVERSITY OF OAK, ELM HILLS"),
        subaward("S-3", "UNIVERSITY OF OAK - ELM HILLS"),
        subaward("S-4", "HILLSDALE UNIVERSITY"),
    ]
    whole = await ask("subawards.search", recipient="University of Oak Elm Hills")
    assert whole.data["count"] == whole.data["total"] == 3
    monkeypatch.setattr(federal_suppliers, "_READ_ALL", 2)
    cut = await ask("subawards.search", recipient="University of Oak Elm Hills")
    assert {row["subaward_number"] for row in cut.data["subawards"]} == {"S-1", "S-2"}
    assert cut.data["total"] is None and cut.page.total is None
    assert "UNIVERSITY OF OAK ELM HILLS, UNIVERSITY OF OAK, ELM HILLS" in notes(cut)


async def test_subcontractor_words_in_another_order(site, ask):
    site.subawards = [subaward("S-1", "BIRCH OAK HAMILTON INC"), subaward("S-2", "HAMILTON LLC")]
    result = await ask("subawards.search", recipient="Hamilton Birch Oak")
    assert [row["subaward_number"] for row in result.data["subawards"]] == ["S-1"]
    assert result.data["total"] == 1 and "No exact match" in notes(result)


async def test_contract_vehicles_are_looked_up_apart(site, ask):
    site.subawards = [
        subaward("S-1"),
        subaward(
            "S-2",
            **{
                "Prime Award ID": "70AAAA26D0002",
                "prime_award_generated_internal_id": "CONT_IDV_70AAAA26D0002_7001",
            },
        ),
    ]
    await ask("subawards.search")
    lookups = [b for b in site.bodies("search/spending_by_award/") if "spending_level" not in b]
    assert {
        tuple(b["filters"]["award_ids"]): b["filters"]["award_type_codes"] for b in lookups
    } == {
        ("70AAAA26C0001",): ["A", "D"],
        ("70AAAA26D0002",): ["IDV_A", "IDV_E"],
    }


async def test_subawards_of_an_agency_that_signs_nothing(site, ask):
    site.offices = [office("Department of Homeland Security", "Harbor Safety Agency", "HSA")]
    site.subawards = [subaward(f"S-{n}") for n in range(3)]

    def count(body):
        paid = body["filters"]["agencies"][0]["type"] == "funding"
        return httpx.Response(200, json={"results": {"subcontracts": 3 * paid, "subgrants": 0}})

    site.override["search/spending_by_award_count/"] = count
    first = await ask("subawards.search", agency="HSA", limit=2)
    assert first.data["agency_role"] == "funding" and first.data["total"] == 3
    assert "awards it paid for" in notes(first) and first.page.next_cursor == "2"
    last = await ask("subawards.search", agency="HSA", limit=2, offset=2)
    assert last.data["count"] == 1 and last.data["agency_role"] == "funding"


async def test_an_agency_on_no_award_points_to_its_department(site, ask):
    site.offices = [office("Department of Homeland Security", "Harbor Safety Agency", "HSA")]
    for capability in ("subawards.search", "recipients.top"):
        result = await ask(capability, agency="HSA")
        assert result.data["count"] == 0 and result.data["agency_role"] == "awarding"
        assert "try agency Department of Homeland Security" in notes(result)
    department = await ask("recipients.top", agency="DHS")
    assert "try agency" not in notes(department)


async def test_the_last_page_gives_no_cursor_that_would_be_refused(site, ask):
    site.override["search/spending_by_award_count/"] = httpx.Response(
        200, json={"results": {"subcontracts": 20_000, "subgrants": 0}}
    )
    site.override["search/spending_by_award/"] = lambda body: httpx.Response(
        200, json={"results": [subaward()] * 100 if "spending_level" in body else []}
    )
    last = await ask("subawards.search", offset=9_900, limit=100)
    assert last.page.next_cursor is None and last.page.total == 20_000
    assert "only about the first 10,000 can be listed" in notes(last)
    before = await ask("subawards.search", offset=9_800, limit=100)
    assert before.page.next_cursor == "9900"


async def test_award_numbers_stay_under_the_publishers_limit(site, ask):
    site.grouped = [grouped(f"70AAAA26C{n:04d}") for n in range(550)]
    site.subawards = [subaward("S-1", **{"Prime Award ID": "70AAAA26C0549"})]
    result = await ask("subawards.search", prime="OAKSTREET001")
    sizes = [
        len(body["filters"].get("award_ids", []))
        for body in site.bodies("search/spending_by_award_count/")
    ]
    assert sum(sizes) == 550 and max(sizes) <= 500
    assert result.data["total"] == 1


async def test_no_subaward_explains_itself(site, ask):
    result = await ask("subawards.search", recipient="Zebra Farm, TX")
    assert result.data["subawards"] == [] and result.data["total"] == 0
    assert "Give the company name alone" in notes(result)
    assert "many reports are late or missing" in notes(result)
    assert result.data["period"] == {"start": "2023-10-01", "end": "2026-12-24"}
    unknown = await ask("subawards.search", prime="Zebra Farm")
    assert unknown.data["total"] == 0 and unknown.page.next_cursor is None


async def test_a_short_page_is_an_error(site, ask):
    site.subawards = [subaward()]
    site.override["search/spending_by_award_count/"] = httpx.Response(
        200, json={"results": {"subcontracts": 2, "subgrants": 0}}
    )
    with pytest.raises(UpstreamError, match="returned 1 of 2 subawards"):
        await ask("subawards.search", agency="DHS")


async def test_equal_subawards_keep_separate_ids(site, ask):
    site.subawards = [subaward(), subaward()]
    rows = (await ask("subawards.search")).data["subawards"]
    assert rows[1]["id"] == f"{rows[0]['id']}-2"


# recipients.top


async def test_top_ranks_the_last_full_fiscal_year(site, ask):
    site.ranking = [
        ranked(OAK, "OAK STREET SYSTEMS, INC.", 90.0),
        ranked(None, "MULTIPLE RECIPIENTS", 80.0, None),
    ]
    result = await ask("recipients.top", naics="31-33", business_type="8a", state="DC")
    first, second = result.data["recipients"]
    assert first == {
        "rank": 1,
        "id": OAK,
        "recipient_id": f"{OAK}-C",
        "name": "OAK STREET SYSTEMS, INC.",
        "uei": "OAKSTREET001",
        "duns": "000000001",
        "amount": 90.0,
        "label": None,
        "link": f"https://www.usaspending.gov/recipient/{OAK}-C/latest",
    }
    assert (second["label"], second["link"], second["duns"]) == ("Not one company", None, None)
    assert result.data["period"] == {
        "start": "2025-10-01",
        "end": "2026-09-30",
        "fiscal_year": 2026,
    }
    assert "Defense contracts appear about 90 days late" in notes(result)
    filters = site.bodies("search/spending_by_category/recipient/")[0]["filters"]
    assert filters["naics_codes"] == ["31", "32", "33"]
    assert filters["award_type_codes"] == ["A", "D", "IDV_A", "IDV_E"]
    assert filters["recipient_type_names"] == ["8a_program_participant"]
    assert filters["recipient_locations"] == [{"country": "USA", "state": "DC"}]


async def test_top_dates_and_running_year(site, ask):
    running = await ask("recipients.top", fiscal_year=2027)
    assert running.data["period"]["end"] == "2026-12-24"
    dated = await ask("recipients.top", start_date="2026-01-01", end_date="2026-03-31")
    assert dated.data["period"] == {
        "start": "2026-01-01",
        "end": "2026-03-31",
        "fiscal_year": None,
    }


async def test_top_pages_to_the_end(site, ask):
    site.ranking = [ranked(f"{n:08d}{OAK[8:]}", f"OAK {n}", 500.0 - n) for n in range(130)]
    seen = []
    for offset, cursor in ((0, "60"), (60, "120"), (120, None)):
        page = await ask("recipients.top", offset=offset, limit=60)
        seen += [row["rank"] for row in page.data["recipients"]]
        assert page.page.next_cursor == cursor and page.data["total"] is None
    assert seen == list(range(1, 131))
    whole = await ask("recipients.top", offset=100, limit=30)
    assert whole.page.next_cursor is None
    beyond = await ask("recipients.top", offset=400)
    assert beyond.data["count"] == 0 and "ends before this offset" in notes(beyond)


def office(top, sub, short=None):
    return {
        "toptier_agency": {"name": top},
        "subtier_agency": {"name": sub, "abbreviation": short},
    }


async def test_an_agency_that_signs_nothing_is_read_as_the_payer(site, ask):
    site.offices = [office("Department of Homeland Security", "Harbor Safety Agency", "HSA")]

    def ranking(body):
        paid = body["filters"]["agencies"][0]["type"] == "funding"
        rows = [ranked(OAK, "OAK STREET SYSTEMS, INC.", 90.0)] if paid else []
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": False}})

    site.override["search/spending_by_category/recipient/"] = ranking
    result = await ask("recipients.top", agency="HSA")
    assert result.data["agency_role"] == "funding" and result.data["count"] == 1
    assert result.data["agency"] == "Harbor Safety Agency"
    assert "awards it paid for" in notes(result)
    assert site.bodies("search/spending_by_category/recipient/")[0]["filters"]["agencies"] == [
        {
            "type": "awarding",
            "tier": "subtier",
            "name": "Harbor Safety Agency",
            "toptier_name": "Department of Homeland Security",
        }
    ]


async def test_paging_goes_on_with_the_payer(site, ask):
    site.offices = [office("Department of Homeland Security", "Harbor Safety Agency", "HSA")]

    def ranking(body):
        paid = body["filters"]["agencies"][0]["type"] == "funding"
        rows = [ranked(OAK, f"OAK {n}", 90.0 - n) for n in range(5)] if paid else []
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": False}})

    site.override["search/spending_by_category/recipient/"] = ranking
    result = await ask("recipients.top", agency="HSA", offset=3, limit=2)
    assert [row["name"] for row in result.data["recipients"]] == ["OAK 3", "OAK 4"]
    assert result.data["agency_role"] == "funding"


async def test_a_page_past_the_end_does_not_switch_to_the_payer(site, ask):
    def ranking(body):
        paid = body["filters"]["agencies"][0]["type"] == "funding"
        rows = [ranked(OAK, f"OAK {n}", 90.0 - n) for n in range(60 if paid else 2)]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": False}})

    site.override["search/spending_by_category/recipient/"] = ranking
    result = await ask("recipients.top", agency="DHS", offset=50)
    assert result.data["count"] == 0 and result.data["agency_role"] == "awarding"


async def test_a_full_page_with_more_to_come_has_a_cursor(site, ask):
    rows = [ranked(f"{n:08d}{OAK[8:]}", f"OAK {n}", 500.0 - n) for n in range(100)]
    site.override["search/spending_by_category/recipient/"] = httpx.Response(
        200, json={"results": rows, "page_metadata": {"hasNext": True}}
    )
    assert (await ask("recipients.top", limit=100)).page.next_cursor == "100"


@pytest.mark.parametrize(
    ("asked", "sent"),
    [("31", ["31"]), ("33", ["33"]), ("44-45", ["44", "45"]), ("48-49", ["48", "49"])],
)
async def test_an_industry_is_counted_as_asked(site, ask, asked, sent):
    await ask("recipients.top", naics=asked)
    filters = site.bodies("search/spending_by_category/recipient/")[0]["filters"]
    assert filters["naics_codes"] == sent


async def test_old_years_have_no_defense_note(site, ask):
    old = await ask("recipients.top", fiscal_year=2020)
    assert "90 days late" not in notes(old)


async def test_agency_names(site, ask):
    departments = ["Agriculture", "Labor", "Energy"]
    site.offices = [
        office(f"Department of {d}", "Office of the Inspector General") for d in departments
    ]
    for asked in ("the Pentagon", "Department of War", "dept. of defense", "DoD"):
        result = await ask("recipients.top", agency=asked)
        assert result.data["agency"] == "Department of Defense"
    with pytest.raises(InvalidOptions, match="More than one agency fits"):
        await ask("recipients.top", agency="Inspector General")
    with pytest.raises(InvalidOptions, match="no agency named Zebra Bureau"):
        await ask("recipients.top", agency="Zebra Bureau")


async def test_an_agency_listed_under_two_departments_is_counted_in_both(site, ask):
    site.offices = [
        office("Department of Homeland Security", "Harbor Safety Agency", "HSA"),
        office("Harbor Safety Agency", "Harbor Safety Agency", "HSA"),
    ]
    await ask("recipients.top", agency="harbor safety agency")
    sent = site.bodies("search/spending_by_category/recipient/")[0]["filters"]["agencies"]
    assert [entry["toptier_name"] for entry in sent] == [
        "Department of Homeland Security",
        "Harbor Safety Agency",
    ]


async def test_empty_ranking_explains_itself(site, ask):
    result = await ask("recipients.top", naics="999999")
    assert result.data["count"] == 0 and "No award matches" in notes(result)


# Failures


async def test_an_ignored_filter_is_an_error(site, ask):
    site.override["search/spending_by_category/recipient/"] = httpx.Response(
        200,
        json={
            "results": [],
            "page_metadata": {"hasNext": False},
            "messages": ["The following filters from the request were not used: ['x']"],
        },
    )
    with pytest.raises(UpstreamError, match="ignored a filter"):
        await ask("recipients.top")


@pytest.mark.parametrize(
    ("status", "body", "error", "words"),
    [
        (400, {"detail": "bad page"}, UpstreamRejected, "bad page"),
        (422, {"detail": "too complex"}, InvalidOptions, "fewer filters"),
        (403, {}, UpstreamError, "firewall"),
        (500, {}, UpstreamError, "USAspending"),
    ],
)
async def test_upstream_failures(site, ask, status, body, error, words):
    site.override["search/spending_by_category/recipient/"] = httpx.Response(status, json=body)
    with pytest.raises(error, match=words):
        await ask("recipients.top")


@pytest.mark.parametrize(
    ("path", "capability", "options", "row", "words"),
    [
        ("recipient/", "recipients.search", {"query": "Oak"}, {"name": "OAK"}, "uei"),
        (
            "search/spending_by_category/recipient/",
            "recipients.top",
            {},
            {"name": "OAK"},
            "amount, code",
        ),
        ("search/spending_by_award/", "subawards.search", {}, {"NAICS": None}, "Sub-Award Amount"),
        (
            "search/spending_by_subaward_grouped/",
            "subawards.search",
            {"prime": "Oak"},
            {"award_id": "1"},
            "subaward_count",
        ),
    ],
)
async def test_missing_columns(site, ask, path, capability, options, row, words):
    site.subawards = [subaward()]
    site.override[path] = httpx.Response(
        200, json={"results": [row], "page_metadata": {"hasNext": False, "total": 1}}
    )
    with pytest.raises(UpstreamError, match=words):
        await ask(capability, **options)


async def test_an_answer_without_results_is_an_error(site, ask):
    site.override["recipient/"] = httpx.Response(200, json={"detail": "moved"})
    with pytest.raises(UpstreamError, match="results are missing"):
        await ask("recipients.search", query="Oak")


async def test_missing_award_types_and_dates(site, ask):
    site.override["references/award_types/"] = httpx.Response(200, json={"grants": {}})
    with pytest.raises(UpstreamError, match="award types"):
        await ask("recipients.top", award_kind="grants")
    site.override["awards/last_updated/"] = httpx.Response(200, json={})
    with pytest.raises(UpstreamError, match="date of its data"):
        await ask("recipients.search", query="Oak")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("recipients.search", {}),
        ("recipients.search", {"query": "O"}),
        ("recipients.search", {"query": "Oak", "state": "Narnia"}),
        ("recipients.search", {"query": "Oak", "limit": 101}),
        ("recipients.search", {"query": "Oak", "host": "example.org"}),
        ("recipients.get", {}),
        ("recipients.get", {"uei": "OAKSTREET001", "duns": "000000001"}),
        ("recipients.get", {"uei": "SHORT"}),
        ("recipients.get", {"recipient_id": "x" * 40}),
        ("subawards.search", {"naics": "541"}),
        ("recipients.top", {"naics": "31-32"}),
        ("subawards.search", {"start_date": "2001-01-01"}),
        ("subawards.search", {"start_date": "2026-02-01", "end_date": "2026-01-01"}),
        ("subawards.search", {"min_amount": 5, "max_amount": 4}),
        ("subawards.search", {"keyword": "it"}),
        ("recipients.top", {"fiscal_year": 2028}),
        ("recipients.top", {"fiscal_year": 2025, "start_date": "2025-01-01"}),
        ("recipients.top", {"product_code": "D-1"}),
    ],
)
async def test_invalid_options(site, ask, capability, options):
    with pytest.raises(ValidationError):
        await ask(capability, **options)
    assert site.asked == []


async def test_answers_are_kept_for_the_next_call(site, ask):
    await ask("recipients.top")
    asked = len(site.asked)
    await ask("recipients.top")
    assert len(site.asked) == asked


def test_primitives_are_declared(settings):
    adapter = build_adapters(settings, None)[0]
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert ids == adapter.primitive_capabilities()


async def test_a_recipient_list_without_a_total_is_not_an_empty_answer(site, ask):
    site.override["recipient/"] = lambda body: httpx.Response(200, json={"results": []})
    with pytest.raises(UpstreamError, match="how many recipients"):
        await ask("recipients.search", query="Oak")


@pytest.mark.parametrize("level", ["P", "C"])
async def test_a_changed_recipient_page_is_not_a_missing_registration(site, ask, level):
    company(site)
    site.override[f"recipient/{OAK}-{level}/"] = httpx.Response(200, json={})
    with pytest.raises(UpstreamError, match="changed its recipient page"):
        await ask("recipients.get", uei="OAKSTREET001")
