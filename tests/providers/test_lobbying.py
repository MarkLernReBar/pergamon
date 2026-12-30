from __future__ import annotations

import json
import re
from datetime import date
from typing import Any
from zlib import crc32

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import lobbying
from pergamon.providers.lobbying import build_adapters

SEARCH = "clients.search"
GET = "clients.get"
FIRM = "firms.clients"
QUARTERS = ["first_quarter", "second_quarter", "third_quarter", "fourth_quarter"]
MONTHS = {1: "04-15", 2: "07-15", 3: "10-15", 4: "12-15"}


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(lobbying, "_today", lambda: date(2026, 11, 20))


def _firm(name: str, **changes: Any) -> dict[str, Any]:
    number = crc32(name.encode())
    row = {
        "id": number,
        "url": f"https://lda.gov/api/v1/registrants/{number}/",
        "house_registrant_id": 77,
        "name": name,
        "description": "Law firm",
        "address_1": "1 Example St",
        "address_2": "Suite 5",
        "address_3": None,
        "address_4": None,
        "city": "Washington",
        "state": "DC",
        "state_display": "District of Columbia",
        "zip": "20001",
        "country": "US",
        "country_display": "United States of America",
        "ppb_country": "US",
        "ppb_country_display": "United States of America",
        "contact_name": "ROBIN SAMPLE",
        "contact_telephone": "+1 202-555-0101",
        "dt_updated": "2026-07-01T17:06:01.269377-04:00",
    }
    return row | changes


def _client(name: str, own: bool | None, **changes: Any) -> dict[str, Any]:
    number = crc32(name.encode()) + 1
    row = {
        "id": number,
        "url": f"https://lda.gov/api/v1/clients/{number}/",
        "client_id": number,
        "name": name,
        "general_description": "Makes widgets",
        "client_government_entity": False,
        "client_self_select": own,
        "state": "TX",
        "state_display": "Texas",
        "country": "US",
        "country_display": "United States of America",
        "ppb_state": "TX",
        "ppb_state_display": "Texas",
        "ppb_country": "US",
        "ppb_country_display": "United States of America",
        "effective_date": "2020-01-01",
    }
    return row | changes


def _person(number: int, last: str, post: str | None = None, new: bool = False) -> dict[str, Any]:
    person = {
        "id": number,
        "prefix": None,
        "prefix_display": None,
        "first_name": "PAT",
        "nickname": None,
        "middle_name": None,
        "last_name": last,
        "suffix": None,
        "suffix_display": None,
    }
    return {"lobbyist": person, "covered_position": post, "new": new}


def _activity(
    code: str, text: str, *people: dict[str, Any], agencies: tuple[str, ...] = ("SENATE",)
) -> dict[str, Any]:
    return {
        "general_issue_code": code,
        "general_issue_code_display": {"PHA": "Pharmacy", "TAX": "Taxation"}.get(code, code),
        "description": text,
        "foreign_entity_issues": None,
        "lobbyists": list(people),
        "government_entities": [{"id": 1, "name": name} for name in agencies],
    }


def _filing(
    number: int,
    firm: str,
    client: str,
    amount: float | None = None,
    quarter: int = 3,
    kind: str = "",
    **changes: Any,
) -> dict[str, Any]:
    own = changes.pop("own", firm == client)
    year = changes.pop("year", 2026)
    names = {"RR": "Registration", "A": "Amendment", "Y": "Report (No Activity)"}
    shown = kind if kind == "RR" else f"{quarter}{kind}" if kind else f"Q{quarter}"
    paid = None if amount is None else f"{amount:.2f}"
    row = {
        "url": f"https://lda.gov/api/v1/filings/{number}/",
        "filing_uuid": f"id-{number}",
        "filing_type": shown,
        "filing_type_display": f"Quarter {quarter} - {names.get(kind, 'Report')}",
        "filing_year": year,
        "filing_period": QUARTERS[quarter - 1],
        "filing_period_display": f"Quarter {quarter}",
        "filing_document_url": f"https://lda.gov/filings/public/filing/id-{number}/print/",
        "filing_document_content_type": "text/html",
        "income": None if own else paid,
        "expenses": paid if own else None,
        "expenses_method": "A" if own else None,
        "expenses_method_display": "A" if own else None,
        "posted_by_name": "Robin Sample",
        "dt_posted": f"{year}-{MONTHS[quarter]}T10:00:00-04:00",
        "termination_date": None,
        "registrant_country": "United States of America",
        "registrant_ppb_country": None,
        "registrant_address_1": "1 Example St",
        "registrant_address_2": "Suite 5",
        "registrant_different_address": False,
        "registrant_city": "Washington",
        "registrant_state": "DC",
        "registrant_zip": "20001",
        "registrant": _firm(firm),
        "client": _client(client, own, **changes.pop("about", {})),
        "lobbying_activities": [_activity("TAX", "Corporate tax", _person(1, "EXAMPLE"))],
        "conviction_disclosures": [],
        "foreign_entities": [],
        "affiliated_organizations": [],
    }
    return row | changes


def _posted(row: dict[str, Any], day: str) -> dict[str, Any]:
    return row | {"dt_posted": f"{day}T09:00:00-04:00"}


class Register:
    """A small copy of the publisher: word starts, whole phrases, 25 rows a page."""

    def __init__(self, rows: list[dict[str, Any]], fail_on: int = 0, status: int = 503) -> None:
        self.rows, self.fail_on, self.status = rows, fail_on, status
        self.asked: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "lda.gov"
        params = dict(request.url.params)
        path = request.url.path.removeprefix("/api/v1/").strip("/")
        self.asked.append((path, dict(params)))
        if self.fail_on and len(self.asked) >= self.fail_on:
            return httpx.Response(self.status, json={"detail": "no"})
        number = int(params.pop("page", 1))
        if path != "filings":
            side = "client" if path == "clients" else "registrant"
            names = {r[side]["name"]: r[side] for r in self.rows}
            found = [row for name, row in names.items() if self._starts(params, side, name)]
            return httpx.Response(200, json={"count": len(found), "next": None, "results": found})
        assert params.pop("ordering") == "-dt_posted"
        rows = sorted(self.rows, key=lambda r: r["dt_posted"], reverse=True)
        found = [row for row in rows for _ in range(self._times(params, row))]
        page = found[(number - 1) * 25 : number * 25]
        more = f"{request.url}&page={number + 1}" if number * 25 < len(found) else None
        return httpx.Response(200, json={"count": len(found), "next": more, "results": page})

    @staticmethod
    def _starts(params: dict[str, str], side: str, name: str) -> bool:
        words = re.findall(r"\w+", name.upper().replace("'", " "))
        asked = params.get(f"{side}_name", "").split()
        return all(any(word.startswith(a) for word in words) for a in asked)

    def _times(self, params: dict[str, str], row: dict[str, Any]) -> int:
        paid = float(row["income"] or row["expenses"] or 0)
        fits = (
            self._starts(params, "client", row["client"]["name"])
            and self._starts(params, "registrant", row["registrant"]["name"])
            and params.get("filing_year", str(row["filing_year"])) == str(row["filing_year"])
            and params.get("filing_period", row["filing_period"]) == row["filing_period"]
            and params.get("filing_type", row["filing_type"]) == row["filing_type"]
            and params.get("client_state", row["client"]["state"]) == row["client"]["state"]
            and params.get("client_country", row["client"]["country"]) == row["client"]["country"]
            and params.get("filing_dt_posted_after", "") <= row["dt_posted"]
            and paid >= float(params.get("filing_amount_reported_min", 0))
        )
        text = params.get("filing_specific_lobbying_issues")
        if not fits or not text:
            return int(fits)
        phrases = re.findall(r'"([^"]+)"', text.lower())
        return sum(
            any(re.search(rf"\b{re.escape(p)}\b", a["description"].lower()) for p in phrases)
            for a in row["lobbying_activities"]
        )


def _adapter(settings: Settings, register: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(register), resolve_dns=False)
    return build_adapters(settings, http)[0]


async def _data(settings: Settings, rows: Any, capability: str, **options: Any) -> dict[str, Any]:
    register = rows if isinstance(rows, Register) else Register(rows)
    result = await call_adapter(_adapter(settings, register), capability, options)
    assert isinstance(result.data, dict)
    return dict(result.data)


ACME = "ACME WIDGETS, INC."
ACME_ROWS = [
    _filing(1, ACME, ACME, 900_000, 1),
    _posted(_filing(2, ACME, ACME, 950_000, 1, "A"), "2026-05-02"),
    _filing(3, "Birch Public Affairs LLC", "Acme Widgets", 60_000, 1),
    _filing(4, "Birch Public Affairs LLC", "Acme Widgets", 70_000, 2),
    _filing(5, "Cedar Law LLP", "BIRCH PUBLIC AFFAIRS OBO ACME WIDGETS INC", 20_000, 2),
    _filing(6, "Cedar Law LLP", "BIRCH PUBLIC AFFAIRS OBO ACME WIDGETS INC", None, 3),
    _filing(7, "Birch Public Affairs LLC", "Acme Widgets", 80_000, 3),
    _filing(8, "Dogwood Group", "Acme Widgets Inc", None, 4, "RR"),
    _filing(9, "Birch Public Affairs LLC", "ACME WIDGETS FOUNDATION", 5_000_000, 3),
    _filing(10, "Birch Public Affairs LLC", "ACMELAB", 10_000, 3),
]


@pytest.mark.asyncio
async def test_get_uses_the_newest_version_and_never_adds_both_kinds(settings: Settings) -> None:
    data = await _data(settings, ACME_ROWS, GET, company="acme widgets")
    third, second, first = data["by_quarter"]
    assert (first["quarter"], first["amount"], first["amount_from"]) == (
        "2026 Q1",
        950_000,
        "company's own report",
    )
    assert (first["company_reported"], first["outside_firms_reported"]) == (950_000, 60_000)
    assert first["reports"] == 2
    assert (second["amount"], second["amount_from"]) == (70_000, "outside firms")
    assert second["paid_by_other_firms_not_added"] == 20_000
    assert (third["amount"], third["reports"], third["company_reported"]) == (80_000, 2, None)
    assert data["total_amount"] == 950_000 + 70_000 + 80_000
    assert data["total_covers"] == ["2026 Q3", "2026 Q2", "2026 Q1"]
    assert data["matched_on"] == "name"
    assert data["company"] == ACME
    assert "Reports after 2026 Q3 are not due yet" in data["note"]
    assert data["complete"] is True
    assert data["retrieved_on"] == "2026-11-20"
    assert "cannot vouch for the data" in data["note"]


@pytest.mark.asyncio
async def test_get_lists_firms_and_similar_names(settings: Settings) -> None:
    data = await _data(settings, ACME_ROWS, GET, company="Acme Widgets")
    firms = data["firms"]
    assert [f["firm"] for f in firms] == [
        ACME,
        "Birch Public Affairs LLC",
        "Cedar Law LLP",
        "Dogwood Group",
    ]
    assert [f["relation"] for f in firms] == ["own staff", *["outside firm"] * 3]
    assert [f["amount"] for f in firms] == [950_000, 210_000, 20_000, None]
    assert firms[2]["hired_through"] == "BIRCH PUBLIC AFFAIRS"
    assert "hired_through" not in firms[1]
    assert firms[2]["reports"][0]["amount_note"] == "Less than $5,000"
    assert "amount" not in firms[3]["reports"][0]
    assert firms[1]["phone"] == "+1 202-555-0101"
    assert firms[1]["contact"] == "ROBIN SAMPLE"
    assert firms[1]["street"] == "1 Example St, Suite 5"
    assert "address_on_report" not in firms[1]
    assert data["firm_count"] == 4
    assert data["other_names"] == [
        {"name": "ACME WIDGETS FOUNDATION", "reports": 1, "amount": 5_000_000}
    ]
    assert "ACME WIDGETS FOUNDATION has larger reports" in data["note"]
    assert "personal" in data["personal_data"]


@pytest.mark.asyncio
async def test_get_pages_through_firms(settings: Settings) -> None:
    adapter = _adapter(settings, Register(ACME_ROWS))
    result = await call_adapter(adapter, GET, {"company": "Acme Widgets", "limit": 1, "offset": 1})
    assert [f["firm"] for f in result.data["firms"]] == ["Birch Public Affairs LLC"]
    assert result.page.next_cursor == "2"
    assert result.page.total == 4
    assert "2 more firms follow. Use offset 2." in result.data["note"]
    past = await call_adapter(adapter, GET, {"company": "Acme Widgets", "offset": 9})
    assert "offset is past the last of 4 firms" in past.data["note"]
    primitive = result.primitives[0]
    assert primitive.name == ACME
    assert primitive.location == "Texas"


@pytest.mark.asyncio
async def test_details_of_a_report(settings: Settings) -> None:
    long = "Alpha " * 200
    row = _filing(1, "Birch", "Acme", 12_500.5)
    row["lobbying_activities"] = [
        _activity(
            "TAX",
            long,
            _person(1, "EXAMPLE", "Counsel, Example Committee", True),
            _person(2, "TESTER"),
            agencies=("SENATE", "Treasury, Dept of"),
        ),
        _activity("PHA", "Pharmacy rules", _person(1, "EXAMPLE"), agencies=("SENATE",)),
    ]
    row["conviction_disclosures"] = [
        {"lobbyist": _person(2, "TESTER")["lobbyist"], "date": "2019-01-02", "description": "Fraud"}
    ]
    row["foreign_entities"] = [
        {
            "name": "ACME HOLDING BV",
            "contribution": "0.00",
            "ownership_percentage": "40.50",
            "address": "1 Voorbeeld",
            "city": "Delft",
            "state": None,
            "state_display": None,
            "country": "NL",
            "country_display": "Netherlands",
            "ppb_city": "London",
            "ppb_state": None,
            "ppb_state_display": None,
            "ppb_country": "GB",
            "ppb_country_display": "United Kingdom",
        }
    ]
    row["affiliated_organizations"] = [
        {
            "name": "WIDGET ALLIANCE",
            "url": "https://example.org/",
            **{f"address_{n}": "2 Example Rd" if n == 1 else None for n in range(1, 5)},
            "city": "Austin",
            "state": "TX",
            "state_display": "Texas",
            "zip": "78701",
            "country": "US",
            "country_display": "United States of America",
            "ppb_state": "TX",
            "ppb_state_display": "Texas",
            "ppb_country": "US",
            "ppb_country_display": "United States of America",
        }
    ]
    row |= {"registrant_address_1": "9 Other St", "termination_date": "2026-09-30"}
    data = await _data(settings, [row], GET, company="Acme", quarter=3)
    firm = data["firms"][0]
    assert firm["amount"] == 12_500.5
    assert firm["ended_on"] == "2026-09-30"
    assert firm["address_on_report"] == "9 Other St, Suite 5, Washington, DC, 20001"
    assert firm["lobbyists"] == [
        {
            "name": "PAT EXAMPLE",
            "former_government_jobs": "Counsel, Example Committee",
            "new": True,
        },
        {"name": "PAT TESTER", "disclosed_conviction": "2019-01-02: Fraud"},
    ]
    assert firm["issues"][0]["details"].endswith("(shortened)")
    assert len(firm["issues"][0]["details"]) < 620
    assert firm["issues"][0]["agencies"] == ["SENATE", "Treasury, Dept of"]
    assert [a["code"] for a in data["issue_areas"]] == ["TAX", "PHA"]
    assert data["agencies"] == ["SENATE", "Treasury, Dept of"]
    owner = data["foreign_owners"][0]
    assert (owner["ownership_percent"], owner["main_office"]) == (40.5, "London, United Kingdom")
    assert data["affiliated_organizations"][0]["website"] == "https://example.org/"
    assert "main_office" not in data["affiliated_organizations"][0]
    assert firm["reports"][0]["report_url"].endswith("/id-1/print/")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "listed"),
    [
        ("McDonalds", "MCDONALD'S CORPORATION"),
        ("mcdonald's", "MCDONALDS CORP"),
        ("Johnson and Johnson", "JOHNSON & JOHNSON SERVICES, INC."),
        ("Johnson & Johnson", "JOHNSON AND JOHNSON"),
        ("Delta Airlines", "DELTA AIR LINES, INC."),
        ("Delta Air Lines", "DELTA AIRLINES INC"),
        ("ATT", "AT&T SERVICES, INC. AND ITS AFFILIATES"),
        ("TMobile", "T-MOBILE USA, INC."),
        ("SC Johnson", "S.C. JOHNSON"),
        ("Amazon.com", "AMAZON.COM SERVICES LLC"),
        ("Amazon", "AMAZON CORPORATE, LLC"),
        ("Meta", "META PLATFORMS, INC. AND VARIOUS SUBSIDIARIES"),
        ("Nestl\u00e9", "NESTLE USA"),
        ("Apex", "ACME (FKA APEX, INC.)"),
        ("Acme", "HOLLY GROUP *ON BEHALF OF ACME)"),
        ("Acme", "HOLLY GROUP O/B/O/ ACME LLC"),
    ],
)
async def test_names_match_however_they_are_spelled(
    settings: Settings, asked: str, listed: str
) -> None:
    data = await _data(settings, [_filing(1, "Birch", listed, 10_000)], GET, company=asked)
    assert data["matched_on"] == "name", data["note"]
    assert data["total_amount"] == 10_000


@pytest.mark.asyncio
async def test_two_spellings_are_one_client(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "DELTA AIRLINES", 1_000), _filing(2, "Oak", "DELTA AIR LINES", 500)]
    for asked in ("Delta Airlines", "Delta Air Lines"):
        data = await _data(settings, rows, GET, company=asked)
        assert data["total_amount"] == 1_500


@pytest.mark.asyncio
async def test_a_registration_does_not_replace_a_report(settings: Settings) -> None:
    rows = [
        _filing(1, "Birch", "Acme", 30_000, 3),
        _posted(_filing(2, "Birch", "Acme", None, 3, "RR"), "2026-11-01"),
        _filing(3, "Birch", "Acme", 20_000, 2),
    ]
    rows[0]["lobbying_activities"] = [_activity("TAX", "New text")]
    rows[1]["lobbying_activities"] = []
    data = await _data(settings, rows, GET, company="Acme")
    assert data["total_amount"] == 50_000
    assert len(data["firms"][0]["reports"]) == 3
    assert [issue["details"] for issue in data["firms"][0]["issues"]] == ["New text"]


@pytest.mark.asyncio
async def test_a_short_name_picks_the_name_with_most_reports(settings: Settings) -> None:
    rows = [
        _filing(1, "Birch", "ORCHID AIR LINES", 10_000, 3),
        _filing(2, "Birch", "ORCHID AIRLINES INC", 20_000, 2),
        _filing(3, "Birch", "ORCHID DENTAL", 90_000, 3),
        _filing(4, "Birch", "ORCHIDEA", 70_000, 3),
        _filing(5, "Birch", "CITY OF ORCHID", 5_000, 3),
    ]
    data = await _data(settings, rows, GET, company="Orchid")
    assert data["matched_on"] == "start_of_name"
    assert data["total_amount"] == 30_000
    assert "No client is listed as just Orchid" in data["note"]
    assert [row["name"] for row in data["other_names"]] == ["ORCHID DENTAL", "CITY OF ORCHID"]


@pytest.mark.asyncio
async def test_the_long_name_of_a_client_is_added(settings: Settings) -> None:
    rows = [
        _filing(1, "Birch", "WIDGET MAKERS OF AMERICA (WIMA)", 30_000),
        _filing(2, "Cedar", "WIMA", 40_000),
        _filing(3, "WIDGET MAKERS OF AMERICA", "WIDGET MAKERS OF AMERICA", 800_000),
    ]
    data = await _data(settings, rows, GET, company="WiMA")
    assert data["total_amount"] == 800_000
    assert data["firm_count"] == 3
    assert "also listed as WIDGET MAKERS OF AMERICA, which was added" in data["note"]
    register = Register(rows, fail_on=2, status=429)
    data = await _data(settings, register, GET, company="WiMA")
    assert data["complete"] is False
    assert "This answer is partial" in data["note"]
    assert data["by_quarter"][0]["all_read"] is False
    assert data["total_amount"] is None
    late = _posted(_filing(3, "WIDGET MAKERS OF AMERICA", "WIDGET MAKERS OF AMERICA"), "2026-10-19")
    more = [_posted(late | {"filing_uuid": f"x-{n}"}, "2026-10-19") for n in range(30)]
    old = [_posted(_filing(50, "Birch", "WIMA", 5_000, 1), "2026-02-01"), *rows[:2], *more]
    data = await _data(settings, Register(old, fail_on=3), GET, company="WIMA")
    assert [q["all_read"] for q in data["by_quarter"]] == [False, False]


@pytest.mark.asyncio
async def test_an_empty_answer_says_why(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "Acme", 10_000, year=2019)]
    data = await _data(settings, rows, GET, company="Acme")
    assert data["company"] is None
    assert data["total_amount"] is None
    assert "No report for 2026. The register does hold the client Acme" in data["note"]
    data = await _data(settings, rows, GET, company="Zebra")
    assert "No client was found under the spelling Zebra" in data["note"]
    data = await _data(settings, rows, FIRM, firm="Birch")
    assert data["firm"] is None
    assert "No report for 2026 Q3. The register does hold the firm Birch" in data["note"]
    data = await _data(settings, rows, SEARCH, issue="widgets")
    assert "No report fits" in data["note"]


@pytest.mark.asyncio
async def test_own_staff_without_the_mark(settings: Settings) -> None:
    """Older reports leave client_self_select empty and small ones have no amount."""
    row = _filing(1, "ACME, INC.", "Acme Inc", None, own=None)
    data = await _data(settings, [row], GET, company="Acme")
    assert data["firms"][0]["relation"] == "own staff"
    assert data["by_quarter"][0]["amount"] is None
    assert data["total_amount"] is None


def _many(count: int, **changes: Any) -> list[dict[str, Any]]:
    return [
        _posted(
            _filing(n, "Birch", f"CLIENT {n:03d}", 1_000 * n, **changes),
            f"2026-10-{1 + n % 28:02d}",
        )
        for n in range(1, count + 1)
    ]


@pytest.mark.asyncio
async def test_firm_clients(settings: Settings) -> None:
    rows = [
        _filing(1, "BIRCH PUBLIC AFFAIRS LLC", "Acme", 50_000),
        _filing(
            2,
            "BIRCH PUBLIC AFFAIRS LLC",
            "Quince",
            90_000,
            about={"effective_date": "2026-07-01"},
        ),
        _filing(3, "BIRCH PUBLIC AFFAIRS LLC", "Rowan", None, 3, "Y"),
        _filing(4, "BIRCHWOOD", "Other", 70_000),
        _posted(_filing(5, "BIRCH PUBLIC AFFAIRS LLC", "Acme", 60_000, 3, "A"), "2026-11-01"),
        _filing(6, "BIRCH PUBLIC AFFAIRS LLC", "Acme", 10_000, 2),
    ]
    data = await _data(settings, rows, FIRM, firm="Birch")
    assert data["period"] == "2026 Q3"
    assert data["firm"]["firm"] == "BIRCH PUBLIC AFFAIRS LLC"
    assert [(c["client"], c["amount"], c["is_new"]) for c in data["clients"]] == [
        ("Quince", 90_000, True),
        ("Acme", 60_000, False),
        ("Rowan", None, False),
    ]
    assert data["clients"][2]["reports"][0]["amount_note"] == "No lobbying in this quarter"
    assert (data["clients_found"], data["new_clients"]) == (3, 1)
    assert data["amount_of_all_clients_found"] == 150_000
    assert data["clients"][0]["lobbyists"] == [{"name": "PAT EXAMPLE"}]
    data = await _data(settings, rows, FIRM, firm="Birch", year=2026, limit=1)
    assert data["clients"][0]["client"] == "Quince"
    assert data["amount_of_all_clients_found"] == 160_000
    data = await _data(settings, rows, FIRM, firm="Birch", sort="newest", limit=1)
    assert data["clients"][0]["client"] == "Quince"


@pytest.mark.asyncio
async def test_firm_pages(settings: Settings) -> None:
    adapter = _adapter(settings, Register(_many(60)))
    result = await call_adapter(adapter, FIRM, {"firm": "Birch", "limit": 2, "offset": 58})
    assert [c["client"] for c in result.data["clients"]] == ["CLIENT 002", "CLIENT 001"]
    assert result.page.total == 60
    assert result.page.next_cursor is None
    assert len(result.source_urls) == 3
    result = await call_adapter(adapter, FIRM, {"firm": "Birch", "offset": 60})
    assert "offset is past the last of 60 clients" in result.data["note"]


@pytest.mark.asyncio
async def test_search_by_issue(settings: Settings) -> None:
    tail = "Other matters. " * 60
    rows = [
        _filing(1, "Birch", "Acme", 10_000),
        _filing(2, "Birch", "Quince", 20_000),
        _filing(3, "Birch", "Rowan", 30_000),
        _filing(4, "Rowan", "Rowan", 300_000),
    ]
    rows[0]["lobbying_activities"] = [
        _activity("PHA", "Data center power"),
        _activity("TAX", f"{tail} The Data Centers Act. {tail}"),
        _activity("BUD", "Nothing related"),
    ]
    rows[1]["lobbying_activities"] = [_activity("PHA", "Data centered design")]
    for row in rows[2:]:
        row["lobbying_activities"] = [_activity("PHA", "Power grid reliability")]
    register = Register(rows)
    data = await _data(settings, register, SEARCH, issue="data center OR power grid")
    asked = register.asked[0][1]
    assert asked["filing_specific_lobbying_issues"] == (
        '"data center" OR "data centers" OR "power grid" OR "power grids"'
    )
    assert (asked["filing_year"], asked["filing_period"]) == ("2026", "third_quarter")
    assert [(c["client"], c["amount"]) for c in data["clients"]] == [
        ("Rowan", 300_000),
        ("Acme", 10_000),
    ]
    assert data["clients"][0]["amount_from"] == "company's own report"
    assert [f["amount"] for f in data["clients"][0]["lobbying_firms"]] == [30_000, 300_000]
    acme = data["clients"][1]
    assert [i["code"] for i in acme["issues"]] == ["PHA", "TAX"]
    assert "Data Centers Act" in acme["issues"][1]["details"]
    assert len(acme["issues"][1]["details"]) < 420
    assert acme["lobbyist_count"] == 0
    assert "Reports do not split it by issue" in data["note"]
    assert data["reports_read"] == 3


@pytest.mark.asyncio
async def test_search_filters_that_the_publisher_does_not_have(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "Acme", 10_000), _filing(2, "Birch", "Quince", 20_000)]
    rows[0]["lobbying_activities"] = [
        _activity("PHA", "Rules", agencies=("Food & Drug Administration (FDA)",))
    ]
    for option in ({"issue_area": "pha"}, {"issue_area": "Pharmacy"}, {"agency": "FDA"}):
        data = await _data(settings, rows, SEARCH, **option)
        assert [c["client"] for c in data["clients"]] == ["Acme"], option
    assert data["clients"][0]["agencies"] == ["Food & Drug Administration (FDA)"]
    data = await _data(settings, rows, SEARCH, issue_area="Banking")
    assert "None of the 2 reports that were read fits" in data["note"]
    with pytest.raises(InvalidOptions, match="PHA Pharmacy"):
        await _data(settings, rows, SEARCH, issue_area="Zeppelins")


@pytest.mark.asyncio
async def test_search_sends_every_filter(settings: Settings) -> None:
    register = Register([])
    await _data(
        settings,
        register,
        SEARCH,
        company="Acme, Inc.",
        firm="Birch & Co",
        state="texas",
        country="us",
        former_post="Example Committee",
        min_amount=5_000,
        posted_from="2026-10-01",
        quarter=2,
    )
    assert register.asked[0][1] == {
        "filing_year": "2026",
        "filing_period": "second_quarter",
        "filing_dt_posted_after": "2026-10-01",
        "lobbyist_covered_position": '"Example Committee" OR "Example Committees"',
        "client_state": "TX",
        "client_country": "US",
        "filing_amount_reported_min": "5000",
        "client_name": "ACME",
        "registrant_name": "BIRCH",
        "ordering": "-dt_posted",
        "page": "1",
    }


@pytest.mark.asyncio
async def test_new_clients_are_the_latest_registrations(settings: Settings) -> None:
    rows = [
        _posted(_filing(n, "Birch", f"CLIENT {n}", None, 4, "RR"), f"2026-11-{n:02d}")
        for n in range(1, 20)
    ]
    rows += [
        _posted(_filing(30, "Birch", "OLD", None, 1, "RR"), "2026-02-01"),
        _filing(31, "Birch", "PAID", 9_000),
    ]
    adapter = _adapter(settings, Register(rows))
    result = await call_adapter(adapter, SEARCH, {"new_clients": True, "limit": 2})
    assert result.data["posted_from"] == "2026-08-22"
    assert result.data["period"] is None
    assert [c["client"] for c in result.data["clients"]] == ["CLIENT 19", "CLIENT 18"]
    assert "amount" not in result.data["clients"][0]["lobbying_firms"][0]
    assert result.data["clients_found"] == 19
    assert result.page.next_cursor == "2"


@pytest.mark.asyncio
async def test_newest_stops_once_it_has_enough(settings: Settings) -> None:
    register = Register(_many(100))
    adapter = _adapter(settings, register)
    result = await call_adapter(adapter, SEARCH, {"sort": "newest", "limit": 5})
    assert len(register.asked) == 1
    assert result.data["complete"] is False
    assert "Reading stopped at enough rows" in result.data["note"]
    assert result.page.next_cursor == "5"
    assert result.page.total is None
    result = await call_adapter(adapter, SEARCH, {"sort": "newest", "limit": 5, "offset": 25})
    assert len(register.asked) == 2
    assert len(result.data["clients"]) == 5


@pytest.mark.asyncio
async def test_a_long_list_is_read_from_the_largest_reports(settings: Settings) -> None:
    rows = [_filing(n, "Birch", f"CLIENT {n:03d}", 10_000) for n in range(200)]
    rows += [_filing(300 + n, "Birch", f"BIG {n:02d}", 250_000 + n) for n in range(12)]
    rows += [_filing(400, "Birch", "HUGE", 2_000_000)]
    register = Register(rows)
    data = await _data(settings, register, SEARCH, limit=3)
    assert [c["client"] for c in data["clients"]] == ["HUGE", "BIG 11", "BIG 10"]
    assert data["min_amount_read"] == 200_000
    assert data["complete"] is False
    assert "only those of $200,000 and more were read" in data["note"]
    assert len(register.asked) == 3
    data = await _data(settings, rows[:90], SEARCH, limit=3)
    assert data["min_amount_read"] is None
    assert data["complete"] is True
    assert data["clients_found"] == 90


@pytest.mark.asyncio
async def test_a_partial_answer_says_so_and_reads_further_next_time(settings: Settings) -> None:
    rows = [_posted(_filing(1, ACME, ACME, 70_000, 2), "2026-07-10")]
    rows += [
        _posted(_filing(n, f"Firm {n}", ACME, 1_000, 3), "2026-10-10" if n < 330 else "2026-06-30")
        for n in range(2, 360)
    ]
    register = Register(rows)
    adapter = _adapter(settings, register)
    result = await call_adapter(adapter, GET, {"company": "Acme Widgets"})
    data = result.data
    assert len(register.asked) == 10
    assert data["complete"] is False
    assert result.cache_ttl_seconds == 0
    assert "This answer is partial. 250 of 359 listed rows were read" in data["note"]
    assert "to answer in time" in data["note"]
    assert [q["all_read"] for q in data["by_quarter"]] == [False]
    assert data["total_amount"] is None
    assert result.page.total is None
    result = await call_adapter(adapter, GET, {"company": "Acme Widgets"})
    assert len(register.asked) == 14
    assert [(q["quarter"], q["all_read"]) for q in result.data["by_quarter"]] == [
        ("2026 Q3", True),
        ("2026 Q2", False),
    ]
    assert "because LDA.gov allows 15 requests a minute" in result.data["note"]
    with pytest.raises(UpstreamRateLimited, match="Try again in") as caught:
        await call_adapter(adapter, GET, {"company": "Other"})
    assert 50 <= int(caught.value.headers["Retry-After"]) <= 61
    adapter._sent.clear()
    result = await call_adapter(adapter, GET, {"company": "Acme Widgets"})
    assert result.data["complete"] is True
    assert result.cache_ttl_seconds is None
    assert result.data["total_amount"] == 358_000 + 70_000


@pytest.mark.asyncio
async def test_a_quarter_is_finished_once_reading_passed_its_start(settings: Settings) -> None:
    rows = [_posted(_filing(1, "ACME", "ACME", 500_000, 3), "2026-10-20")]
    rows += [_posted(_filing(n, "Birch", f"ACME {n}", 1, 2), "2026-06-30") for n in range(2, 40)]
    data = await _data(settings, Register(rows, fail_on=2, status=500), GET, company="Acme")
    assert data["complete"] is False
    assert data["by_quarter"][0]["all_read"] is True
    assert data["total_amount"] == 500_000
    assert "because LDA.gov failed on a later page" in data["note"]


@pytest.mark.asyncio
async def test_time_runs_out(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lobbying, "_CALL_SECONDS", -1.0)
    near = [_filing(n, "Birch", f"QUINCEY {n}", 1_000) for n in range(1, 40)]
    old = _posted(_filing(50, "Birch", "QUINCE", 1_000, 1), "2026-04-01")
    data = await _data(settings, [*near, old], GET, company="Quince")
    assert "No client called Quince was in the part that was read" in data["note"]
    register = Register(_many(60))
    data = await _data(settings, register, FIRM, firm="Birch")
    assert len(register.asked) == 1
    assert "to answer in time" in data["note"]


@pytest.mark.asyncio
async def test_failures(settings: Settings) -> None:
    with pytest.raises(UpstreamError, match="HTTP 503"):
        await _data(settings, Register([], fail_on=1), GET, company="Acme")
    with pytest.raises(UpstreamRejected):
        await _data(settings, Register([], fail_on=1, status=400), GET, company="Acme")
    adapter = _adapter(settings, lambda _: httpx.Response(200, json={"results": []}))
    with pytest.raises(UpstreamError, match="changed the form"):
        await call_adapter(adapter, GET, {"company": "Acme"})


@pytest.mark.parametrize(
    ("today", "due"),
    [
        (date(2026, 11, 20), (2026, 3)),
        (date(2026, 10, 20), (2026, 2)),
        (date(2026, 10, 21), (2026, 3)),
        (date(2027, 1, 5), (2026, 3)),
        (date(2027, 1, 21), (2026, 4)),
    ],
)
def test_latest_due(today: date, due: tuple[int, int]) -> None:
    assert lobbying._latest_due(today) == due


@pytest.mark.asyncio
async def test_a_future_period_is_refused(settings: Settings) -> None:
    for options in ({"year": 2027}, {"year": 2027, "quarter": 1}):
        with pytest.raises(InvalidOptions, match="has not started"):
            await _data(settings, [], GET, company="Acme", **options)


@pytest.mark.asyncio
async def test_large_matches_stay_when_the_last_pass_is_partial(settings: Settings) -> None:
    """The large reports are old here, so the last pass stops long before them."""
    rows = [
        _posted(_filing(n, "Birch", f"SMALL {n:03d}", 10_000), "2026-11-01") for n in range(300)
    ]
    rows += [_posted(_filing(n, "Birch", f"BIG {n}", n * 1_000), "2026-10-02") for n in (300, 1500)]
    data = await _data(settings, rows, SEARCH, state="TX", limit=100)
    assert [c["client"] for c in data["clients"][:3]] == ["BIG 1500", "BIG 300", "SMALL 000"]
    assert data["min_amount_read"] == 200_000
    assert data["complete"] is False
    assert "Every report of $200,000 and more was read. Smaller ones were read" in data["note"]
    register = Register(rows, fail_on=4)
    data = await _data(settings, register, SEARCH, state="TX", limit=100)
    assert [c["client"] for c in data["clients"][:2]] == ["BIG 1500", "BIG 300"]
    assert "because LDA.gov failed on a later page" in data["note"]
    data = await _data(settings, Register(rows, fail_on=2), SEARCH, state="TX", limit=100)
    assert data["clients"][0]["client"] == "SMALL 000"
    assert "Those of $1,000,000 and more were not all read" in data["note"]
    assert "This answer is partial. Reading stopped because LDA.gov failed" in data["note"]


@pytest.mark.asyncio
async def test_the_floors_follow_min_amount_and_offset(settings: Settings) -> None:
    rows = [_filing(n, "Birch", f"CLIENT {n:03d}", 700_000) for n in range(120)]
    rows += [_filing(200 + n, "Birch", f"HUGE {n}", 2_000_000) for n in range(5)]
    register = Register(rows)
    await _data(settings, register, SEARCH, min_amount=500_000, limit=1)
    assert register.asked[1][1]["filing_amount_reported_min"] == "1000000"
    assert {a[1]["filing_amount_reported_min"] for a in register.asked} == {"500000", "1000000"}
    data = await _data(settings, register, SEARCH, min_amount=500_000, limit=10)
    assert {a[1]["filing_amount_reported_min"] for a in register.asked} == {"500000", "1000000"}
    assert data["complete"] is True
    adapter = _adapter(settings, Register(rows))
    result = await call_adapter(adapter, SEARCH, {"limit": 5})
    assert (result.data["min_amount_read"], result.page.next_cursor) == (1_000_000, "5")
    data = await _data(settings, rows, SEARCH, limit=3, offset=3)
    assert data["min_amount_read"] == 200_000
    assert [c["client"] for c in data["clients"]] == ["HUGE 3", "HUGE 4", "CLIENT 000"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "own", "other"),
    [
        ("ExxonMobil", "EXXON MOBIL CORP", "EXXONMOBIL"),
        ("exxonmobil", "EXXON MOBIL CORP", "EXXONMOBIL"),
        ("Exxon Mobil", "EXXON MOBIL CORP", "EXXONMOBIL"),
        ("US Chamber of Commerce", "CHAMBER OF COMMERCE OF THE U.S.A.", "US CHAMBER OF COMMERCE"),
        (
            "Chamber of Commerce of the USA",
            "CHAMBER OF COMMERCE OF THE U.S.A.",
            "US CHAMBER OF COMMERCE",
        ),
        ("US Steel", "UNITED STATES STEEL CORPORATION", "U.S. STEEL"),
        ("United States Steel", "US STEEL CORP", "UNITED STATES STEEL"),
        ("CocaCola", "COCA-COLA COMPANY", "THE COCA COLA COMPANY"),
        ("cocacola", "COCA-COLA COMPANY", "THE COCA COLA COMPANY"),
        ("HomeDepot", "THE HOME DEPOT", "HOME DEPOT INC"),
        ("Mc Donalds", "MCDONALD'S CORPORATION", "MCDONALDS"),
        (
            "BlueCross BlueShield Association",
            "BLUE CROSS AND BLUE SHIELD ASSOCIATION",
            "BLUE CROSS BLUE SHIELD ASSOCIATION",
        ),
        ("MasterCard", "MASTERCARD WORLDWIDE", "MASTERCARD"),
        ("OpenAI", "OPENAI OPCO, LLC", "OPENAI"),
        ("SpaceX", "SPACE EXPLORATION TECHNOLOGIES CORP.", "SPACEX"),
        ("Delta Airlines", "DELTA AIR LINES, INC.", "DELTA AIRLINES"),
        ("Quince Health Group", "QUINCEHEALTH GROUP INC", "QUINCE HEALTH GROUP"),
        ("Williams", "THE WILLIAMS COMPANIES, INC.", "WILLIAMS COS"),
        ("P&G", "THE PROCTER AND GAMBLE COMPANY", "PROCTER & GAMBLE"),
    ],
)
async def test_the_own_report_is_found_under_every_spelling(
    settings: Settings, asked: str, own: str, other: str
) -> None:
    rows = [_filing(1, own, own, 900_000), _filing(2, "Birch", other, 50_000)]
    data = await _data(settings, rows, GET, company=asked)
    assert (data["total_amount"], data["matched_on"]) == (900_000, "name"), data["note"]
    assert data["by_quarter"][0]["outside_firms_reported"] == 50_000
    data = await _data(settings, rows, SEARCH, company=asked)
    assert sum(c["amount"] for c in data["clients"]) in (900_000, 950_000)


@pytest.mark.asyncio
async def test_a_short_name_is_said(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "GOOGLE CLIENT SERVICES LLC", 5_000)]
    for typed in ("Alphabet", "Alphabet, Inc.", "ALPHABET INC"):
        for capability in (GET, SEARCH):
            data = await _data(settings, rows, capability, company=typed)
            assert f"{typed} was read as Google." in data["note"]
    assert data["clients_found"] == 1
    for typed in ("P & G", "p and g", "P&G"):
        assert lobbying._full_name(typed) == "Procter and Gamble"
    assert lobbying._full_name("PG&E") == "PG&E"


@pytest.mark.asyncio
async def test_us_names_are_one_row_in_a_search(settings: Settings) -> None:
    name = "CHAMBER OF COMMERCE OF THE U.S.A."
    rows = [_filing(1, name, name, 900_000), _filing(2, "Birch", "US CHAMBER OF COMMERCE", 5_000)]
    data = await _data(settings, rows, SEARCH, company="US Chamber of Commerce")
    assert [c["amount"] for c in data["clients"]] == [900_000]


@pytest.mark.asyncio
async def test_the_legal_name_with_its_own_report_is_counted(settings: Settings) -> None:
    rows = [
        _filing(1, "Birch", "QUINCE", 70_000),
        _filing(2, "QUINCE HEALTHCARE, INC.", "QUINCE HEALTHCARE, INC.", 1_500_000),
        _filing(3, "Cedar", "QUINCE HEALTHCARE", 20_000),
        _filing(4, "QUINCE DENTAL", "QUINCE DENTAL", 90_000),
        _filing(5, "Birch", "QUINCE FARMS", 9_000_000),
    ]
    data = await _data(settings, rows, GET, company="Quince")
    assert data["company"] == "QUINCE HEALTHCARE, INC."
    assert data["matched_on"] == "name_and_start_of_name"
    assert data["total_amount"] == 1_500_000
    assert data["firm_count"] == 3
    assert "reports its own lobbying and was counted as the same company" in data["note"]
    assert {row["name"] for row in data["other_names"]} == {"QUINCE DENTAL", "QUINCE FARMS"}
    rows.append(_filing(6, "QUINCE", "QUINCE", 80_000))
    data = await _data(settings, rows, GET, company="Quince")
    assert (data["matched_on"], data["total_amount"]) == ("name", 80_000)


@pytest.mark.asyncio
async def test_short_joined_letters_do_not_match_another_company(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "QR&S ELECTRIC COMPANY", 40_000)]
    data = await _data(settings, rows, GET, company="Q&R")
    assert data["company"] is None
    assert "No client was found under the spelling Q&R" in data["note"]
    data = await _data(settings, [_filing(1, "Birch", "ELM FARMS", 5_000)], GET, company="Elm")
    assert data["matched_on"] == "start_of_name"
    assert "No client is listed as just Elm" in data["note"]
    assert "the only close name" in data["note"]


@pytest.mark.asyncio
async def test_a_spelling_that_was_not_read_in_full(settings: Settings) -> None:
    """The name itself was read, so its amount stands and the answer says what is open."""
    rows = [_filing(n, "Birch", f"QUINCEY {n}", 1_000) for n in range(1, 40)]
    rows.append(_filing(50, "Birch", "QUINCETREE", 70_000))
    data = await _data(settings, Register(rows, fail_on=3), GET, company="Quincetree")
    assert data["total_amount"] == 70_000
    assert data["complete"] is False
    assert "Other spellings of the name were not all read" in data["note"]
    data = await _data(settings, rows, GET, company="Quincetree")
    assert data["complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "used"),
    [
        ("Treasury", ["Treasury, Dept of"]),
        ("Department of the Treasury", ["Treasury, Dept of"]),
        ("Treasury Department", ["Treasury, Dept of"]),
        ("US Dept. of Energy", ["Energy, Dept of"]),
        ("Department of War", ["Defense, Dept of (DOD)"]),
        ("National Institutes of Health", ["Natl Institutes of Health (NIH)"]),
        ("International Trade Administration", ["Intl Trade Administration (ITA)"]),
        ("Environmental Protection Agency", ["Environmental Protection Agency (EPA)"]),
        ("Congress", ["SENATE", "HOUSE OF REPRESENTATIVES"]),
        ("library of congress", ["Library of Congress (LOC)"]),
    ],
)
async def test_agency_names_as_people_say_them(
    settings: Settings, asked: str, used: list[str]
) -> None:
    rows = [_filing(1, "Birch", "Acme", 10_000), _filing(2, "Birch", "Quince", 20_000)]
    rows[0]["lobbying_activities"] = [_activity("TAX", "Rules", agencies=(used[0],))]
    rows[1]["lobbying_activities"] = [_activity("TAX", "Rules", agencies=("Peace Corps",))]
    data = await _data(settings, rows, SEARCH, agency=asked)
    assert [c["client"] for c in data["clients"]] == ["Acme"]
    assert data["agencies_used"] == used


@pytest.mark.asyncio
async def test_an_unknown_agency_is_refused(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Close names are .*Postal Service"):
        await _data(settings, [], SEARCH, agency="Postal Police")
    for name in ("Zeppelins", "Agency"):
        with pytest.raises(InvalidOptions, match="Use a name such as FDA"):
            await _data(settings, [], SEARCH, agency=name)


@pytest.mark.asyncio
async def test_a_running_quarter_is_named_everywhere(settings: Settings) -> None:
    rows = [_filing(1, "Birch", "Acme", 10_000, 4)]
    wanted = "2026 Q4 is not finished. Those for 2026 Q4 are due on 20 January 2027"
    for capability, options in (
        (GET, {"company": "Acme"}),
        (GET, {"company": "Zebra"}),
        (SEARCH, {"issue": "tax"}),
        (SEARCH, {"issue": "zebra"}),
        (FIRM, {"firm": "Birch"}),
        (FIRM, {"firm": "Zebra"}),
    ):
        data = await _data(settings, rows, capability, year=2026, quarter=4, **options)
        assert wanted in data["note"], options
        assert data["period_finished"] is False
        data = await _data(settings, rows, capability, year=2026, quarter=3, **options)
        assert "not finished" not in data["note"]
        assert data["period_finished"] is True


@pytest.mark.asyncio
async def test_search_amounts_say_what_they_cover(settings: Settings) -> None:
    rows = [
        _filing(1, "Birch", "Acme", 10_000, 1, year=2025),
        _filing(2, "Birch", "Acme", 20_000, 3, year=2025),
        _filing(3, "Birch", "Acme", 90_000, 2, year=2025, about={"state": "DC"}),
    ]
    data = await _data(settings, rows, SEARCH, state="TX", year=2025)
    assert data["clients"][0]["amount"] == 30_000
    assert data["clients"][0]["quarters_counted"] == ["2025 Q3", "2025 Q1"]
    assert "adds only the reports that fit this search. clients.get gives" in data["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "text", "found"),
    [
        ("HR 1", "Tax parts of H.R. 1, the Example Act", True),
        ("hr1", "Tax parts of H.R.1, the Example Act", True),
        ("H.R. 1", "Implementation of HR 1", True),
        ("H.R. 1", "Implementation of H.R. 10", False),
        ("S 5", "S. 5 and others", True),
        ("U.S. 301", "S. 301 and others", False),
        ("health care costs", "Healthcare costs", True),
        ("cybersecurity", "Cyber security of ports", True),
    ],
)
async def test_other_spellings_of_an_issue(
    settings: Settings, asked: str, text: str, found: bool
) -> None:
    row = _filing(1, "Birch", "Acme", 10_000)
    row["lobbying_activities"] = [_activity("TAX", "Nothing"), _activity("PHA", text)]
    data = await _data(settings, [row], SEARCH, issue=asked)
    assert [[i["code"] for i in c["issues"]] for c in data["clients"]] == (
        [["PHA"]] if found else []
    )


@pytest.mark.asyncio
async def test_a_small_or_is_explained(settings: Settings) -> None:
    data = await _data(settings, [], SEARCH, issue="drug pricing or insulin")
    assert "Write OR in capitals" in data["note"]
    data = await _data(settings, [], SEARCH, issue="drug pricing OR insulin")
    assert "Write OR in capitals" not in data["note"]


@pytest.mark.asyncio
async def test_issue_areas_are_named_and_short_words_are_not_guessed(settings: Settings) -> None:
    data = await _data(settings, [], SEARCH, issue_area="trade")
    assert data["issue_areas_used"] == ["Trade (domestic/foreign)"]
    data = await _data(settings, [], SEARCH, issue_area="Bank")
    assert data["issue_areas_used"] == ["Banking", "Bankruptcy"]
    with pytest.raises(InvalidOptions, match="No issue area is called AI. Use issue"):
        await _data(settings, [], SEARCH, issue_area="AI")


@pytest.mark.asyncio
async def test_own_costs_of_a_firm_are_not_client_income(settings: Settings) -> None:
    rows = [_filing(1, "BIRCH LLP", "Acme", 60_000), _filing(2, "BIRCH LLP", "BIRCH LLP", 750_000)]
    data = await _data(settings, rows, FIRM, firm="Birch")
    assert (data["amount_of_all_clients_found"], data["own_lobbying_costs"]) == (60_000, 750_000)
    data = await _data(settings, rows[:1], FIRM, firm="Birch")
    assert "own_lobbying_costs" not in data


@pytest.mark.asyncio
async def test_places(settings: Settings) -> None:
    model = _adapter(settings, Register([])).capability(SEARCH).input_model
    for typed, code in (
        ("Puerto Rico", "PR"),
        ("guam", "GU"),
        ("D.C.", "DC"),
        ("Washington, D.C.", "DC"),
        ("new york", "NY"),
        ("tx", "TX"),
    ):
        assert model.model_validate({"state": typed}).state == code
    assert model.model_validate({"country": "uk"}).country == "GB"
    with pytest.raises(InvalidOptions, match="country XX is not a code"):
        await _data(settings, Register([], fail_on=1, status=400), SEARCH, country="XX")
    with pytest.raises(UpstreamRejected):
        await _data(settings, Register([], fail_on=1, status=400), SEARCH, state="TX")


@pytest.mark.asyncio
async def test_a_firm_that_filled_in_the_wrong_box(settings: Settings) -> None:
    row = _filing(1, "Birch", "Acme", None) | {"expenses": "50000.00"}
    data = await _data(settings, [row], GET, company="Acme")
    assert data["firms"][0]["relation"] == "outside firm"
    spend = data["by_quarter"][0]
    assert (spend["company_reported"], spend["outside_firms_reported"]) == (None, 50_000)


@pytest.mark.asyncio
async def test_a_subcontractor_of_a_renamed_firm_is_not_added(settings: Settings) -> None:
    rows = [
        _filing(1, "BIRCH LLC", "ACME", 60_000),
        _filing(2, "Cedar", "BIRCH (FKA OLD BIRCH STRATEGIES) (ON BEHALF OF ACME, INC.", 10_000),
    ]
    spend = (await _data(settings, rows, GET, company="Acme"))["by_quarter"][0]
    assert spend["outside_firms_reported"] == 60_000
    assert spend["paid_by_other_firms_not_added"] == 10_000


@pytest.mark.asyncio
async def test_html_codes_are_read(settings: Settings) -> None:
    about = {"general_description": "&#226;\u20ac\u2039Bridges &amp; roads"}
    row = _filing(1, "Birch", "HOLLY, ELM &AMP; OAK LLC", 10_000, about=about)
    client = (await _data(settings, [row], FIRM, firm="Birch"))["clients"][0]
    assert client["client"] == "HOLLY, ELM & OAK LLC"
    assert client["description"] == "Bridges & roads"


@pytest.mark.asyncio
async def test_the_former_post_that_matched_is_shown(settings: Settings) -> None:
    row = _filing(1, "Birch", "Acme", 10_000)
    row["lobbying_activities"] = [
        _activity(
            "TAX",
            "Tax",
            _person(1, "EXAMPLE", "Counsel, Senate Example Committee"),
            _person(2, "TESTER", "Clerk"),
        )
    ]
    data = await _data(settings, [row], SEARCH, former_post="Senate Example Committee")
    assert data["clients"][0]["lobbyist_count"] == 2
    assert data["clients"][0]["lobbyists_with_that_post"] == [
        {"name": "PAT EXAMPLE", "former_government_jobs": "Counsel, Senate Example Committee"}
    ]
    data = await _data(settings, [row], SEARCH)
    assert "lobbyists_with_that_post" not in data["clients"][0]


@pytest.mark.asyncio
async def test_newest_first_and_only_quarters(settings: Settings) -> None:
    rows = [
        _posted(_filing(1, "Birch", "OLDER", 90_000), "2026-10-01"),
        _posted(_filing(2, "Birch", "NEWER", 10_000), "2026-10-09"),
        _posted(_filing(3, "Birch", "OLDER", 90_000, 2), "2026-07-01"),
        _filing(4, "Birch", "HALF", 5_000) | {"filing_period": "mid_year"},
    ]
    data = await _data(settings, rows, SEARCH, sort="newest", year=2026)
    assert [c["client"] for c in data["clients"]] == ["NEWER", "OLDER"]


@pytest.mark.asyncio
async def test_the_first_day_with_a_firm_counts(settings: Settings) -> None:
    rows = [
        _filing(n, "BIRCH LLC", name, 10_000, n, about={"effective_date": day, "id": n})
        for n, name, day in ((1, "ACME", "2019-05-01"), (2, "ACME INC", "2021-06-01"))
    ]
    data = await _data(settings, rows, GET, company="Acme")
    assert data["firms"][0]["client_since"] == "2019-05-01"
    data = await _data(settings, rows, FIRM, firm="Birch", year=2026)
    assert data["clients"][0]["client_since"] == "2019-05-01"


@pytest.mark.asyncio
async def test_a_longer_firm_name_is_said(settings: Settings) -> None:
    rows = [_filing(1, "BIRCH HILL", "Acme", 10_000), _filing(2, "BIRCH LAKE", "Rowan", 10_000)]
    rows.append(_filing(3, "BIRCH HILL", "Quince", 10_000))
    data = await _data(settings, rows, FIRM, firm="Birch")
    assert data["firm"]["firm"] == "BIRCH HILL"
    assert "No firm is listed as just Birch. This is the match with the most" in data["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("day", "whole"), [("2026-06-30", True), ("2026-07-01", False)])
async def test_the_day_on_which_a_quarter_is_read(
    settings: Settings, day: str, whole: bool
) -> None:
    rows = [_posted(_filing(1, "ACME", "ACME", 500_000, 3), "2026-10-20")]
    rows += [_posted(_filing(n, "Birch", f"ACME {n}", 1, 2), day) for n in range(2, 40)]
    data = await _data(settings, Register(rows, fail_on=2, status=500), GET, company="Acme")
    assert data["by_quarter"][0]["all_read"] is whole


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"state": "Ontario"}),
        (SEARCH, {"country": "Japan"}),
        (SEARCH, {"issue": "--"}),
        (SEARCH, {"min_amount": 10**9}),
        (SEARCH, {"min_amount": 10_000, "new_clients": True}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"offset": 5_001}),
        (SEARCH, {"lobbyist": "x"}),
        (GET, {}),
        (GET, {"company": "Acme", "year": 2007}),
        (GET, {"company": "Acme", "quarter": 5}),
        (FIRM, {"firm": "B"}),
    ],
)
def test_bad_options(settings: Settings, capability: str, options: dict[str, Any]) -> None:
    model = _adapter(settings, Register([])).capability(capability).input_model
    with pytest.raises(ValidationError):
        model.model_validate(options)


def test_description_and_cases(settings: Settings) -> None:
    adapter = _adapter(settings, Register([]))
    assert "cannot vouch" in (adapter.descriptor.license or "")
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    with open("scripts/cases/lobbying.json", encoding="utf-8") as file:
        cases = json.load(file)
    assert [case["capability"] for case in cases] == [SEARCH, GET, FIRM]
    for case in cases:
        adapter.capability(case["capability"]).input_model.model_validate(case["options"])
