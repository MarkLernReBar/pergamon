"""Layoff notices of the states, with invented companies."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import date
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from openpyxl import Workbook
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import layoff_readers, warn_notices
from pergamon.providers.layoff_readers import NOT_READ, STATES, build, by_columns, days
from pergamon.providers.warn_notices import WarnNoticesAdapter


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0)
    monkeypatch.setattr(warn_notices, "_GAP", 0)


WINDOW = {"notice_from": "2026-01-01", "notice_to": "2026-12-20"}


def table(headings: list[str], *rows: list[str]) -> str:
    lines = ["".join(f"<th>{h}</th>" for h in headings)]
    lines += ["".join(f"<td>{cell}</td>" for cell in row) for row in rows]
    return "<table>" + "".join(f"<tr>{line}</tr>" for line in lines) + "</table>"


def workbook(name: str, *rows: list[Any]) -> bytes:
    book = Workbook()
    book.active.title = name
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def pdf(*pages: list[tuple[float, float, str]]) -> bytes:
    """A small PDF with one text piece for each place. ``) -9000 (`` in it is a wide step."""
    objects = [
        "<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Count {len(pages)}/Kids["
        + " ".join(f"{4 + 2 * n} 0 R" for n in range(len(pages)))
        + "]>>",
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    for number, pieces in enumerate(pages):
        text = "\n".join(f"BT /F1 9 Tf 1 0 0 1 {x} {y} Tm [({t})] TJ ET" for x, y, t in pieces)
        objects.append(
            "<</Type/Page/Parent 2 0 R/MediaBox[0 0 800 600]/Resources<</Font<</F1 3 0 R>>>>"
            f"/Contents {5 + 2 * number} 0 R>>"
        )
        objects.append(f"<</Length {len(text)}>>stream\n{text}\nendstream")
    out = "%PDF-1.4\n"
    places = []
    for number, body in enumerate(objects, 1):
        places.append(len(out))
        out += f"{number} 0 obj{body}endobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{place:010} 00000 n \n" for place in places)
    out += f"trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF"
    return out.encode("latin-1")


def adapter(settings: Settings, handler: Any) -> WarnNoticesAdapter:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return WarnNoticesAdapter(settings, http)


async def search(settings: Settings, handler: Any, **options: Any) -> dict[str, Any]:
    found = await call_adapter(adapter(settings, handler), "layoffs.search", {**WINDOW, **options})
    return found.data


def answers(replies: dict[str, Any]) -> Any:
    """Reply by a part of the address. Anything else is a page that does not exist."""

    def handler(request: httpx.Request) -> httpx.Response:
        for part, body in replies.items():
            if part in str(request.url):
                if isinstance(body, dict):
                    return httpx.Response(200, json=body)
                return httpx.Response(200, content=body)
        return httpx.Response(404)

    return handler


TEXAS_HEAD = [
    "NOTICE_DATE",
    "JOB_SITE_NAME",
    "COUNTY_NAME",
    "WDA_NAME",
    "TOTAL_LAYOFF_NUMBER",
    "LayOff_Date",
    "WFDD_RECEIVED_DATE",
    "CITY_NAME",
]


def texas(*rows: list[Any]) -> bytes:
    return workbook("WARN", TEXAS_HEAD, *rows)


def test_dates_are_read_in_every_form() -> None:
    text = "12/1/2026 12:00:00 AM, 3-4-26, Dec 01, 2026, February 2, 2026, 2026-05-06, 2/30/2026"
    assert days(text) == [
        date(2026, 12, 1),
        date(2026, 3, 4),
        date(2026, 12, 1),
        date(2026, 2, 2),
        date(2026, 5, 6),
    ]
    assert days("April 4/10") == []


@pytest.mark.parametrize(
    ("text", "number", "words"),
    [
        ("1,250", 1250, None),
        ("3 (remote)", 3, "3 (remote)"),
        ("120 (31 in ID)", None, "120 (31 in ID)"),
        ("up to 80", None, "up to 80"),
        ("25 - 30", None, "25 - 30"),
        ("Unknown", None, None),
    ],
)
def test_a_number_of_workers_is_only_given_when_it_is_one_number(
    text: str, number: int | None, words: str | None
) -> None:
    notice = build("WA", {"company": "Birch Mills", "notice": "1/2/2026", "workers": text}, "u")
    assert notice and (notice.workers, notice.workers_text) == (number, words)


def test_updates_and_actions() -> None:
    row = {"company": "UPDATE 2 - Birch Mills", "notice": "1/2/2026", "action": "Plant Closing"}
    notice = build("WI", row, "u")
    assert notice and notice.company == "Birch Mills"
    assert notice.is_update
    assert notice.action == "closure"
    undated = build("WI", {"company": "Birch Mills", "notice": "N/A"}, "u")
    assert undated and undated.dated() is None
    assert build("WI", {"company": "", "notice": "1/2/2026"}, "u") is None


def test_a_table_without_its_columns_is_an_error() -> None:
    with pytest.raises(UpstreamError, match=r"Texas has changed.*not evidence"):
        by_columns("TX", [["Name", "Date"]], {"company": "Employer"})


async def test_texas_workbook_with_filters_and_paging(settings: Settings) -> None:
    book = texas(
        [
            "2026-03-02",
            "Birch Mills, Inc.",
            "Dallas",
            "x",
            140,
            "2026-05-01",
            "2026-03-03",
            "Irving",
        ],
        ["2026-04-02", "Oak Freight", "Harris", "x", 90, "2025-05-01", "2026-04-03", "Houston"],
        ["2025-04-02", "Elm Foods", "Harris", "x", 500, "2025-06-01", "2025-04-03", "Houston"],
    )
    handler = answers({"listings-2026": book})
    data = await search(settings, handler, states=["Texas"])
    assert data["total_matches"] == 2
    first, second = data["notices"]
    assert first["company"] == "Oak Freight"
    assert "long before the notice" in first["check"]
    assert second == {
        "company": "Birch Mills, Inc.",
        "state": "TX",
        "address": None,
        "city": "Irving",
        "county": "Dallas",
        "employees_affected": 140,
        "notice_date": "2026-03-02",
        "effective_date": "2026-05-01",
        "layoff_type": None,
        "action": None,
        "source_url": STATES["TX"].page,
        "list_url": STATES["TX"].page,
        "received_date": "2026-03-03",
    }
    for options, names in (
        ({"company_name": "birch mills"}, ["Birch Mills, Inc."]),
        ({"company_name": "BirchMills"}, ["Birch Mills, Inc."]),
        ({"company_name": "Birch Foods"}, []),
        ({"place": "houston"}, ["Oak Freight"]),
        ({"min_employees": 100}, ["Birch Mills, Inc."]),
        ({"effective_from": "2026-01-01"}, ["Birch Mills, Inc."]),
        ({"effective_to": "2025-12-31"}, ["Oak Freight"]),
        ({"limit": 1, "offset": 1}, ["Birch Mills, Inc."]),
    ):
        data = await search(settings, handler, states=["TX"], **options)
        assert [n["company"] for n in data["notices"]] == names, options


async def test_notices_without_a_number_are_named_when_size_counts(settings: Settings) -> None:
    file = texas(
        ["2026-03-02", "Birch Mills", "Dallas", "x", 140, "2026-05-01", "", "Irving"],
        ["2026-03-03", "Oak Freight", "Harris", "x", "Unknown", "2026-05-01", "", "Houston"],
    )
    data = await search(
        settings, answers({"listings-2026": file}), states=["TX"], min_employees=100
    )
    assert [n["company"] for n in data["notices"]] == ["Birch Mills"]
    assert "1 more fit but give no number of workers. They are left out." in data["note"]


async def test_a_missing_new_year_is_named_and_a_missing_list_is_an_error(
    settings: Settings,
) -> None:
    book = texas(["2025-12-20", "Birch Mills", "Dallas", "x", 1, "2026-02-01", "", "Irving"])
    found = await call_adapter(
        adapter(settings, answers({"listings-2025": book})),
        "layoffs.search",
        {"states": ["TX"], "notice_from": "2025-12-01", "notice_to": "2026-01-05"},
    )
    assert found.data["total_matches"] == 1
    assert "TX had no list for 2026" in found.data["note"]
    with pytest.raises(UpstreamError):
        await search(settings, answers({}), states=["TX"])


async def test_a_state_that_fails_is_named_beside_the_others(settings: Settings) -> None:
    book = texas(["2026-03-02", "Birch Mills", "Dallas", "x", 140, "2026-05-01", "", "Irving"])
    handler = answers({"listings-2026": book, "warn-notices/": "<p>Moved</p>"})
    data = await search(settings, handler, states=["TX", "VA", "MN"])
    assert data["queried_states"] == ["TX"]
    assert "Virginia has changed" in data["not_read"]["Virginia"]
    assert data["not_read"]["Minnesota"] == NOT_READ["MN"][1]


async def test_an_odd_file_of_one_state_does_not_hide_the_others(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def odd(*_: Any, **__: Any) -> Any:
        raise TypeError("no such cell")

    book = texas(["2026-03-02", "Birch Mills", "Dallas", "x", 140, "2026-05-01", "", "Irving"])
    monkeypatch.setitem(STATES, "VA", replace(STATES["VA"], read=odd))
    data = await search(settings, answers({"listings-2026": book}), states=["TX", "VA"])
    assert data["queried_states"] == ["TX"]
    assert "cannot read" in data["not_read"]["Virginia"]
    with pytest.raises(UpstreamError, match="Virginia"):
        await search(settings, answers({}), states=["VA"])


async def test_a_state_without_a_reader_says_so(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Minnesota"):
        await search(settings, answers({}), states=["minnesota"])
    with pytest.raises(ValidationError, match="not a US state"):
        await search(settings, answers({}), states=["Atlantis"])


async def test_virginia_drops_the_contact_person(settings: Settings) -> None:
    head = [
        "Company",
        "Notice Date",
        "Impact Date",
        "Employees Affected",
        "Location",
        "Contact Person",
        "Notice Type",
    ]
    row = [
        "<a href='/files/birch.pdf'>Birch Mills</a><br>1 Head Office Way",
        "03/02/2026",
        "05/01/2026",
        "40",
        "Salem, VA",
        "Synthetic Person 555-0100",
        "Closure",
    ]
    data = await search(settings, answers({"virginia": table(head, row)}), states=["VA"])
    notice = data["notices"][0]
    assert notice["company"] == "Birch Mills"
    assert notice["city"] == "Salem"
    assert notice["action"] == "closure"
    assert notice["source_url"] == "https://virginiaworks.gov/files/birch.pdf"
    assert "Synthetic Person" not in json.dumps(data)


async def test_new_jersey_pdf_with_wrapped_and_merged_cells(settings: Settings) -> None:
    file = pdf(
        [
            (38, 580, "2026 WARN Notices"),
            (38, 560, "Company"),
            (106, 560, "City"),
            (157, 560, "Month Posted"),
            (211, 560, "Effective Date"),
            (306, 560, "Workforce Affected"),
            (38, 550, "Birch Mills"),
            (106, 550, "Newark"),
            (157, 550, "January"),
            (211, 550, "4/12/26 - 5/1/26"),
            (306, 550, "55"),
            (38, 540, "Oak Freight and"),
            (38, 530, "Storage"),
            (106, 530, "New Providence February"),
            (211, 530, "4/30/26"),
            (306, 530, "61"),
            (38, 520, "Elm Foods Newark March"),
            (211, 520, "5/2/26"),
            (306, 520, "240 \\(Newark\\), 41 \\(Camden\\)"),
        ],
        [
            (38, 580, "2026 WARN Notices"),
            (38, 560, "Ash Labs"),
            (106, 560, "Atlantic"),
            (106, 550, "City"),
            (157, 550, "April 6/1/26 77"),
        ],
    )
    data = await search(settings, answers({"2026_WARN": file}), states=["NJ"])
    rows = {n["company"]: n for n in data["notices"]}
    assert list(rows) == ["Ash Labs", "Elm Foods", "Oak Freight and Storage", "Birch Mills"]
    assert rows["Birch Mills"]["effective_until"] == "2026-05-01"
    assert rows["Birch Mills"]["notice_month"] == "2026-01"
    assert rows["Birch Mills"]["notice_date"] is None
    assert rows["Oak Freight and Storage"]["city"] == "New Providence"
    assert rows["Elm Foods"]["city"] == "Newark"
    assert rows["Elm Foods"]["employees_affected"] is None
    assert rows["Elm Foods"]["employees_as_written"] == "240 (Newark), 41 (Camden)"
    assert (rows["Ash Labs"]["city"], rows["Ash Labs"]["employees_affected"]) == (
        "Atlantic City",
        77,
    )
    # The largest number counts for the filter.
    data = await search(settings, answers({"2026_WARN": file}), states=["NJ"], min_employees=200)
    assert [n["company"] for n in data["notices"]] == ["Elm Foods"]


async def test_south_carolina_pdf_stops_at_its_sums(settings: Settings) -> None:
    heads = [
        (122, 590, "Company"),
        (283, 590, "County"),
        (342, 590, "Notice Date"),
        (416, 590, "Layoff/Closure Date"),
        (529, 590, "Impacted"),
        (589, 590, "Layoff/Closure"),
        (781, 590, "Address"),
    ]

    def line(y: int, name: str, number: str) -> list[tuple[float, float, str]]:
        return [
            (24, y, name),
            (270, y, "Aiken"),
            (349, y, "3/2/2026"),
            (419, y, "5/1/2026 - 6/1/2026"),
            (546, y, number),
            (582, y, "Permanent Layoff"),
            (670, y, "9 Mill Rd., Aiken, SC 29801"),
        ]

    file = pdf(
        [(425, 598, "Start Date: 1/1/2026"), *heads, *line(570, "Birch Mills", "1,200")],
        [
            (425, 598, "Start Date: 1/1/2026"),
            *heads,
            *line(570, "Oak Freight", "8"),
            (24, 560, "Total WARN: 2 1208"),
            (24, 550, "Aiken"),
        ],
    )
    link = "<a href='/files/2026.pdf'>2026 Layoff Notification Report</a>"
    data = await search(settings, answers({"2026.pdf": file, "reports": link}), states=["SC"])
    assert [(n["company"], n["employees_affected"]) for n in data["notices"]] == [
        ("Birch Mills", 1200),
        ("Oak Freight", 8),
    ]
    assert data["notices"][0]["address"] == "9 Mill Rd., Aiken, SC 29801"
    assert data["notices"][0]["notice_date"] == "2026-03-02"


async def test_pennsylvania_sections(settings: Settings) -> None:
    page = """<h2>2026</h2><button class='cmp-accordion__button' aria-controls='m'>March</button>
      <div id='m'><button class='cmp-accordion__button' aria-controls='c'>Birch Mills</button>
      <div id='c'><p>9 Mill Rd, York, PA 17401</p><p>COUNTY: York<br># AFFECTED: 107<br>
      EFFECTIVE DATE: beginning 5/1/2026; ending 7/1/2026<br>CLOSURE OR LAYOFF: Layoff</p></div>
      </div>"""
    data = await search(settings, answers({"pa.gov": page}), states=["PA"])
    notice = data["notices"][0]
    assert notice["address"] == "9 Mill Rd, York, PA 17401"
    assert (notice["county"], notice["employees_affected"], notice["notice_month"]) == (
        "York",
        107,
        "2026-03",
    )
    assert (notice["effective_date"], notice["effective_until"]) == ("2026-05-01", "2026-07-01")
    with pytest.raises(UpstreamError, match="Pennsylvania"):
        await search(settings, answers({"pa.gov": "<h2>2026</h2>"}), states=["PA"])


async def test_georgia_asks_as_its_page_does_and_opens_the_notice(settings: Settings) -> None:
    page = (
        '<script>{"processing":true,"ajax":{"url":"\\/x","type":"POST","data":{"action":"gv",'
        '"nonce":"abc","atts":{"id":"7"}}},"stateKey":1}</script>'
    )
    link = "<a href='https://www.tcsg.edu/warn-public-view/entry/5/'>GA1</a>"
    entry = "".join(
        f"<div class='gv-field-57-{number}'><span class='gv-field-label'>x</span>{text}</div>"
        for number, text in (
            (4, "Birch Mills"),
            (10, "Bibb"),
            (40, "9 Mill Rd Macon, Georgia"),
            (23, "Plant Closing"),
            (26, "05/01/2026"),
            (21, "44"),
            (13, "Synthetic Person"),
        )
    )
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "admin-ajax" in request.url.path:
            asked.append(request.content.decode())
            row = {"0": link, "1": "Birch Mills", "2": "03/02/2026", "3": "44"}
            return httpx.Response(200, json={"recordsTotal": 1, "data": [row]})
        return httpx.Response(200, text=entry if "entry" in request.url.path else page)

    data = await search(settings, handler, states=["GA"])
    assert "nonce=abc" in asked[0] and "atts%5Bid%5D=7" in asked[0]
    notice = data["notices"][0]
    assert (notice["address"], notice["county"]) == ("9 Mill Rd Macon, Georgia", "Bibb")
    assert (notice["effective_date"], notice["action"]) == ("2026-05-01", "closure")
    assert "Synthetic Person" not in json.dumps(data)


def joblink(request: httpx.Request) -> httpx.Response:
    head = ["Employer", "City", "ZIP", "LWIB Area", "Notice Date \u25bc", "WARN Type"]
    if request.url.path.endswith("/lookups/1") or request.url.path.endswith("/warn_lookups/1"):
        return httpx.Response(
            200,
            text="<main><dt>Address</dt><dd>9 Mill Rd</dd><dd>Topeka</dd><dt>Notice Date</dt>"
            "<dd>x</dd><dt>Number of Employees Affected</dt><dd>75</dd></main>",
        )
    row = ["<a href='/search/warn_lookups/1'>Birch Mills</a>", "Topeka", "66601", "1"]
    return httpx.Response(200, text=table(head, [*row, "03/02/2026", "WARN"]))


async def test_joblink_gives_the_number_from_the_notice_page(settings: Settings) -> None:
    data = await search(settings, joblink, states=["KS"])
    notice = data["notices"][0]
    assert (notice["employees_affected"], notice["address"]) == (75, "9 Mill Rd, Topeka")
    assert notice["source_url"].endswith("/search/warn_lookups/1")
    data = await search(settings, joblink, states=["KS"], min_employees=100)
    assert data["notices"] == []
    assert "Kansas" in data["note"]


async def test_washington_reads_the_next_page_with_the_hidden_fields(settings: Settings) -> None:
    head = [
        "Company",
        "Location",
        "Layoff Start Date",
        "# of Workers",
        "Closure Layoff",
        "Type of Layoff",
        "Received Date",
    ]

    def page(name: str, more: str) -> str:
        row = [name, "Kent", "5/1/2026", "12", "Closure", "Permanent", "3/2/2026"]
        return f"<input type='hidden' name='__VIEWSTATE' value='s1'>{table(head, row)}{more}"

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append(request.content.decode())
            return httpx.Response(200, text=page("Oak Freight", ""))
        return httpx.Response(200, text=page("Birch Mills", "Page$2"))

    data = await search(settings, handler, states=["WA"])
    assert [n["company"] for n in data["notices"]] == ["Birch Mills", "Oak Freight"]
    assert "__VIEWSTATE=s1" in sent[0] and "Page%242" in sent[0]


async def test_florida_splits_name_and_address(settings: Settings) -> None:
    head = [
        "Company Name",
        "State Notification Date",
        "Layoff Date",
        "Employees Affected",
        "Industry",
    ]
    row = ["<b>Birch Mills</b><br>9 Mill Rd<br>TAMPA, FL", "03-02-26", "05-01-26 thru 06-01-26"]
    page = table(head, ["1 2", "", "", "", ""], [*row, "68", "Manufacturing"])
    data = await search(settings, answers({"WarnList": page}), states=["FL"], industry="manufact")
    notice = data["notices"][0]
    assert (notice["company"], notice["address"]) == ("Birch Mills", "9 Mill Rd TAMPA, FL")
    assert notice["effective_until"] == "2026-06-01"


async def test_michigan_reads_labels(settings: Settings) -> None:
    html = (
        "<h3>Birch Mills</h3><ul><li>Site address: 9 Mill Rd, Flint</li><li>County: Genesee</li>"
        "<li>Type of company action: Company closure</li><li>Layoff date: 5/1/2026</li>"
        "<li>Number of jobs impacted: 90</li></ul>"
    )
    item = {"Html": html, "Url": "/leo/searchdata/2026/03/02/birch"}
    reply = {"Count": 1, "Results": [item]}
    data = await search(settings, answers({"michigan": reply}), states=["MI"])
    notice = data["notices"][0]
    assert (notice["received_date"], notice["county"], notice["employees_affected"]) == (
        "2026-03-02",
        "Genesee",
        90,
    )
    with pytest.raises(UpstreamError, match="Michigan"):
        await search(settings, answers({"michigan": {"Count": 0}}), states=["MI"])
    empty = {"Count": 1, "Results": [{"Html": "<p>New layout</p>", "Url": "/leo/other"}]}
    with pytest.raises(UpstreamError, match="Michigan"):
        await search(settings, answers({"michigan": empty}), states=["MI"])


async def test_a_bot_check_is_no_empty_list(settings: Settings) -> None:
    page = "<html><script src='/_Incapsula_Resource?x'></script></html>"
    with pytest.raises(UpstreamError, match="bot check"):
        await search(settings, answers({"utah": page}), states=["UT"])


async def test_the_list_of_states_names_every_state(settings: Settings) -> None:
    found = await call_adapter(adapter(settings, answers({})), "states.list", {})
    assert found.data["count"] == len(STATES)
    assert len(STATES) + len(NOT_READ) == 51
    assert not set(STATES) & set(NOT_READ)
    assert all(state.page.startswith("https://") for state in STATES.values())
    assert layoff_readers.PROVIDER == WarnNoticesAdapter.provider_id


def seen(data: dict[str, Any], *fields: str) -> list[tuple[Any, ...]]:
    return [tuple(notice.get(field) for field in fields) for notice in data["notices"]]


async def test_ohio_csv_below_its_format_line(settings: Settings) -> None:
    lines = (
        "s,s,h,s,s,s,s,s,s\n,,,,,,,,\n"
        "Company,Date Received,URL,City/County,Layoff/Closure,Potential Number Affected,"
        "Layoff Date,Phone Number,Union\n"
        "Birch Mills,3/2/2026,https://dam.example/birch.pdf,Marion/Marion,Closure,150,5/1/2026,"
        "(555) 555-0100,N\n"
    )
    data = await search(settings, answers({"2026-warn-notice.csv": lines}), states=["OH"])
    assert seen(
        data, "company", "city", "county", "employees_affected", "received_date", "action"
    ) == [("Birch Mills", "Marion", "Marion", 150, "2026-03-02", "closure")]
    assert "555-0100" not in json.dumps(data)
    with pytest.raises(UpstreamError, match="Ohio has changed"):
        await search(settings, answers({"2026-warn-notice.csv": "a,b\n1,2"}), states=["OH"])


async def test_iowa_follows_the_link_to_its_event_log(settings: Settings) -> None:
    page = (
        '<a href="/media/1/download">WARN Data by Year</a><a href="/media/2/download">'
        "WARN Event Log (ADA Compliant)</a>"
    )
    heads = "Company|Street Address|City|County|State|ZIP|Notice Type|Number of Employees Affected"
    book = workbook(
        "WARN Log",
        ["Notices over time"],
        [*heads.split("|"), "Notice Date", "Layoff Date", "Local Workforce Area", "Industry"],
        ["Birch Mills", "1 Elm St", "Ames", "Story", "IA", 50010, "Closing", 40]
        + [date(2026, 3, 2), date(2026, 5, 1), "Central", "Food"],
        ["Birch Mills", "1 Elm St", "Ames", "Story", "IA", 50010, "Amendment", 45]
        + [date(2026, 4, 2), date(2026, 5, 9), "Central", "Food"],
    )
    replies = {"warn/notices": page, "/media/2/": book}
    data = await search(settings, answers(replies), states=["IA"])
    assert seen(data, "employees_affected", "notice_date", "action", "is_update") == [
        (45, "2026-04-02", None, True),
        (40, "2026-03-02", "closure", None),
    ]
    with pytest.raises(UpstreamError, match="no event log"):
        await search(settings, answers({"warn/notices": "<p>Moved</p>"}), states=["IA"])


async def test_louisiana_pdf_with_wrapped_cells(settings: Settings) -> None:
    head = [(43, 560, "Company Name Address"), (306, 560, "Notice"), (488, 560, "Industry")]
    first = [
        (36, 590, "Page 1 of 2"),
        *head,
        (41, 540, "Birch"),
        (41, 528, "Mills LLC"),
        (156, 540, "1 Elm Street,"),
        (156, 528, "Monroe, LA 71201 3/02/26 5/01/26 81 Food"),
        (488, 516, "Manufacturing"),
        (41, 500, "Oak Foods"),
        (156, 500, "2 Oak Road Delhi, LA 71232"),
        (304, 500, "4/02/26 6/01/26 1,200 Retail"),
    ]
    second = [*head, (41, 540, "Ash Freight 3 Ash Dr. Houma, LA 70360 5/02/26 7/01/26 9 Transport")]
    replies = {"WarnNotices2026.pdf": pdf(first, second)}
    data = await search(settings, answers(replies), states=["LA"], notice_from="2025-06-01")
    assert seen(data, "company", "address", "employees_affected", "industry") == [
        ("Ash Freight", "3 Ash Dr. Houma, LA 70360", 9, "Transport"),
        ("Oak Foods", "2 Oak Road Delhi, LA 71232", 1200, "Retail"),
        ("Birch Mills LLC", "1 Elm Street, Monroe, LA 71201", 81, "Food Manufacturing"),
    ]
    assert "start in 2026" in data["note"]
    odd = pdf([*head, (41, 540, "Birch Mills"), (156, 540, "Monroe, LA in spring")])
    with pytest.raises(UpstreamError, match="told apart"):
        await search(settings, answers({"WarnNotices2026.pdf": odd}), states=["LA"])


async def test_north_dakota_pdf_with_a_row_in_one_string(settings: Settings) -> None:
    gap = ") -9000 ("

    def row(*cells: str) -> str:
        return gap.join(cells)

    rows = [
        row("Birch Mills", "Minot, ND", "3/2/2026 beginning 5/1/2026", "111"),
        "Oak Foods \\(formerly",
        "Oak\\)",
        row("Fargo, ND", "4/2/2026", "Not stated", "25+"),
    ]
    head = [(52, 560, "Company Name Location WARN Dated"), (543, 560, "Notes")]
    file = pdf([*head, *((52, 540 - 20 * n, text) for n, text in enumerate(rows))])
    data = await search(settings, answers({"jobsnd.com": file}), states=["ND"])
    assert seen(data, "company", "city", "employees_affected", "effective_date") == [
        ("Oak Foods (formerly Oak)", "Fargo, ND", 25, None),
        ("Birch Mills", "Minot, ND", 111, "2026-05-01"),
    ]
    with pytest.raises(UpstreamError, match="Notes"):
        await search(settings, answers({"jobsnd.com": pdf([(52, 540, "Moved")])}), states=["ND"])


async def test_connecticut_asks_for_each_year(settings: Settings) -> None:
    def letter(year: int, **facts: str) -> dict[str, Any]:
        name = f"rapid_response/warn_documents/{year}/Birch Mills.pdf"
        dated = {"warn_document_date": f"{year}-03-02", "affected_company": "Birch Mills"}
        return {"name": name, "blobProperties": {**dated, **facts, "union": "Local 1"}}

    def handler(request: httpx.Request) -> httpx.Response:
        asked = request.url.params
        assert asked["prefix"] == "/rapid_response/warn_documents" and asked["module"] == "WARN"
        year, number = int(asked["latestDocumentYear"]), int(asked["pageIndex"])
        facts = {"number_of_impacted_workers": str(year + number), "closing_dates_": "5-1-26"}
        return httpx.Response(200, json={"totalPages": 2, "blobItems": [letter(year, **facts)]})

    data = await search(settings, handler, states=["CT"], notice_from="2025-01-01")
    assert sorted(seen(data, "employees_affected", "action", "effective_date")) == [
        (workers, "closure", "2026-05-01") for workers in (2025, 2026, 2026, 2027)
    ]
    for body in ({"blobItems": []}, {"totalPages": 1, "blobItems": [letter(2020)]}):
        with pytest.raises(UpstreamError, match="Connecticut has changed"):
            await search(settings, answers({"ct.gov": body}), states=["CT"])


def by_name(data: dict[str, Any], *fields: str) -> dict[str, tuple[Any, ...]]:
    return {n["company"]: tuple(n.get(field) for field in fields) for n in data["notices"]}


async def test_a_yearly_file_that_repeats_the_year_before_counts_once(settings: Settings) -> None:
    old = ["2025-03-02", "Birch Mills", "Dallas", "x", 10, "2025-05-01", "", "Irving"]
    # Two sites with the same row in one file are two notices.
    new = ["2026-03-02", "Oak Freight", "Dallas", "x", 20, "2026-05-01", "", "Irving"]
    handler = answers({"listings-2025": texas(old), "listings-2026": texas(new, new, old)})
    data = await search(settings, handler, state="TX", notice_from="2025-01-01")
    assert [n["company"] for n in data["notices"]] == ["Oak Freight", "Oak Freight", "Birch Mills"]


def texas_table(*rows: tuple[str, str]) -> bytes:
    fields = {"county_name": "Harris", "wda_name": "x", "total_layoff_number": "120"}
    fields |= {"layoff_date": "2020-01-10T00:00:00.000", "city_name": "Houston"}
    named = [{"notice_date": f"{d}T00:00:00.000", "job_site_name": n, **fields} for d, n in rows]
    return json.dumps(named).encode()


async def test_texas_reads_its_table_for_2019_and_when_the_files_are_down(
    settings: Settings,
) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "data.texas.gov":
            return httpx.Response(503)
        asked.append(request.url.params["$where"])
        return httpx.Response(200, content=texas_table(("2019-12-02", "Elm Foods")))

    window = {"notice_from": "2019-01-01", "notice_to": "2019-12-31"}
    data = await search(settings, handler, state="TX", **window)
    assert by_name(data, "city", "employees_affected", "notice_date", "effective_date") == {
        "Elm Foods": ("Houston", 120, "2019-12-02", "2020-01-10")
    }
    assert asked == ["notice_date between '2019-01-01T00:00:00' and '2019-12-31T23:59:59'"]
    data = await search(settings, handler, state="TX", **window | {"notice_to": "2020-12-31"})
    assert "files did not open" in data["note"]
    for body in ({"error": True}, b"[{}]"):
        with pytest.raises(UpstreamError, match="Texas has changed"):
            await search(settings, answers({"data.texas.gov": body}), state="TX", **window)


async def test_california_takes_the_city_after_the_double_space(settings: Settings) -> None:
    heads = "County/Parish|Notice Date|Processed Date|Effective Date|Company|Layoff/ Closure"
    book = workbook(
        "Detailed WARN Report ",
        ["Report"],
        [*heads.split("|"), "No. Of\nEmployees", "Address", "Related Industry"],
        ["San Mateo County", date(2026, 6, 26), date(2026, 7, 1), date(2026, 7, 29)]
        + ["Birch Mills", "Layoff Permanent", 103, "1 Elm Way  South San Francisco CA 94080"]
        + ["31-33 Manufacturing"],
        ["Alameda County", date(2026, 6, 26), date(2026, 7, 1), date(2026, 7, 29)]
        + ["Oak Freight", "Closure Permanent", 9, "1 Elm Way 2 Oak Road Oakland CA 94607", "Food"],
    )
    data = await search(settings, answers({"warn_report1": book}), state="CA")
    assert by_name(data, "city", "address", "layoff_type", "action", "industry") == {
        "Birch Mills": (
            "South San Francisco",
            "1 Elm Way South San Francisco CA 94080",
            "Layoff Permanent",
            "layoff",
            "Manufacturing",
        ),
        "Oak Freight": (
            None,
            "1 Elm Way 2 Oak Road Oakland CA 94607",
            "Closure Permanent",
            "closure",
            "Food",
        ),
    }
    assert "starts on 2026-07-01" in data["note"]


async def test_maryland_reads_each_year_and_names_only_a_sure_city(settings: Settings) -> None:
    heads = ["Notice Date", "NAICS Code", "Company", "Location", "Local Area", "Total Employees"]
    heads += ["Effective Date", "Type"]

    def row(day: str, name: str, address: str, number: str = "7") -> list[str]:
        return [day, "1", name, address, "Harford", number, "05/01/2026", "Mass Layoff"]

    now = table(
        heads,
        row("03/02/2026", "Birch Mills", "20 Elm Street, Suite 202 Baltimore, MD 21201", "25 - 30"),
        row("03/03/2026", "Oak Freight", "9 Mill Rd., Unit E Bel Air, MD 21014"),
        row("03/04/2026", "Elm Foods", "9 Long Road Walnut Creek, CA 94598"),
        row("03/05/2026", "Ash Labs", "PO Box 60 Barstow, MD 20610"),
    )
    past = table(heads, row("03/02/2025", "Fir Works", "1 Main Street SE Cumberland, MD 21502"))
    handler = answers({"warn2025": past, "employment/warn": now})
    data = await search(settings, handler, state="Maryland", notice_from="2025-01-01")
    assert by_name(data, "city") == {
        "Birch Mills": ("Baltimore",),
        "Oak Freight": ("Bel Air",),
        "Elm Foods": (None,),
        "Ash Labs": (None,),
        "Fir Works": ("Cumberland",),
    }
    birch = next(n for n in data["notices"] if n["company"] == "Birch Mills")
    assert (birch["employees_affected"], birch["employees_as_written"]) == (None, "25 - 30")


async def test_wisconsin_codes_are_put_in_words(settings: Settings) -> None:
    heads = ["Company", "City", "Affected Workers (Change)", "Notice Received"]
    heads += ["Original Notice Type / Update Type", "Layoff Begin Date", "NAICS Description"]
    rows = [
        [name, "Racine", "40", "3/2/2026", code, "5/1/2026", "Food", "Racine"]
        for name, code in (("Birch Mills", "WR"), ("Oak Freight", "CL"), ("Elm Foods", "LS, AW"))
    ]
    page = table([*heads, "County"], *rows)
    data = await search(settings, answers({"dwd.wisconsin.gov": page}), state="WI")
    assert by_name(data, "layoff_type", "action", "is_update") == {
        "Birch Mills": ("Workforce reduction", "layoff", None),
        "Oak Freight": ("Facility closure", "closure", None),
        "Elm Foods": ("Update: layoff schedule, number of affected workers", None, True),
    }


async def test_indiana_shows_undated_rows_only_beside_a_company_search(
    settings: Settings,
) -> None:
    heads = ["Company", "City", "Affected Workers", "Notice Date", "LO/CL Date"]
    heads += ["Description of Work/Industry", "Notice Type"]
    blank = ["N/A"] * 5
    page = table(
        heads,
        ["Birch Mills", "Gary", "40-50", "3/2/2026", "2/29/2026", "Food", "LO"],
        ["Birch Mills-Revised (4/15/26)", "Gary", *blank],
        ["Birch Mills -Revised", "Gary", *blank],
        ["Oak Freight", "Gary", "5", "3/2/2026", "5/1/2026", "Food", "LO/CL"],
    )
    handler = answers({"in.gov": page})
    data = await search(settings, handler, state="IN", company_name="birch")
    revised, first = data["notices"]
    assert (revised["notice_date"], revised["received_date"]) == (None, "2026-04-15")
    assert "day of a revision" in revised["check"]
    assert (first["employees_affected"], first["employees_as_written"]) == (None, "40-50")
    # The day does not exist, so only the words are shown.
    assert (first["effective_date"], first["effective_as_written"]) == (None, "2/29/2026")
    undated = data["undated_notices"]
    assert [(n["company"], n["notice_date"], n["is_update"]) for n in undated] == [
        ("Birch Mills", None, True)
    ]
    data = await search(settings, handler, state="IN")
    assert "undated_notices" not in data
    assert "1 rows of any year have no readable date" in data["note"]
    assert by_name(data, "action")["Oak Freight"] == ("closure or layoff",)


async def test_iowa_adds_first_notices_that_its_event_log_dropped(settings: Settings) -> None:
    link = '<a href="/media/2/download">WARN Event Log</a>'
    heads = ["Company", "City", "County", "Notice Type", "Notice Date", "Layoff Date", "Industry"]

    def row(name: str, kind: str, day: int, number: int) -> list[Any]:
        return [name, "Ames", "Story", kind, date(2026, 3, day), date(2026, 5, day), "Food"] + [
            "1 Elm St",
            number,
        ]

    log = workbook(
        "WARN Log",
        [*heads, "Street Address", "Number of Employees Affected"],
        row("Birch Mills", "Closing", 2, 41),
        row("Oak Freight", "Amendment - Change in Date", 9, 5),
    )
    first = workbook(
        "2026",
        [*heads, "Address ", "Emp #"],
        row("Birch Mills Inc", "Closing", 2, 40),
        row("Oak Freight", "Mass Layoff", 3, 5),
    )
    replies = {"warn/notices": link, "/media/2/": log}
    data = await search(settings, answers({**replies, "/media/1190/": first}), state="IA")
    assert seen(data, "company", "employees_affected", "layoff_type", "is_update") == [
        ("Oak Freight", 5, "Update: Amendment - Change in Date", True),
        ("Oak Freight", 5, "Mass Layoff", None),
        ("Birch Mills", 41, "Closing", None),
    ]
    data = await search(settings, answers(replies), state="IA")
    assert data["total_matches"] == 2
    assert "log of first notices did not open" in data["note"]


async def test_florida_names_the_years_it_had_no_time_for(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = ["Company Name", "State Notification Date", "Layoff Date", "Employees Affected"]
    row = ["<b>Birch Mills</b><br>9 Mill Rd<br>TAMPA, FL", "03-02-26", "05-01-26", "68", "Food"]
    page = table([*head, "Industry"], ["1 2", "", "", "", ""], row)
    monkeypatch.setattr(layoff_readers, "_FL_SECONDS", -1)
    data = await search(
        settings, answers({"year=2026": page}), state="FL", notice_from="2024-01-01"
    )
    assert data["total_matches"] == 1
    assert "before 2026 were not read" in data["note"]


@pytest.mark.parametrize(
    ("asked", "company", "fits"),
    [
        ("walmart", "Wal-Mart Stores", True),
        ("Wells Farg", "Wells Fargo Bank", True),
        ("Genen", "Genentech, Inc.", True),
        ("Foods Tyson", "Tyson Foods, Inc.", True),
        ("Foods", "BirchFoods", False),
        ("Mill", "Miller Works", False),
    ],
)
def test_company_names(asked: str, company: str, fits: bool) -> None:
    assert warn_notices._named(asked, company) is fits


def test_how_far_back_a_search_goes() -> None:
    options = warn_notices.NoticeSearch.model_validate
    to = {"notice_to": "2026-12-01"}
    assert options(to).window()[0] == date(2025, 12, 1)
    assert options({"company_name": "Birch", **to}).window()[0] == date(2023, 12, 2)
    assert options({"state": "texas", "states": ["TX", "OH"]}).asked() == ["TX", "OH"]
    assert options({"state": "IN", "notice_from": "2008-01-01"}).window()[0] == date(2008, 1, 1)
    for wrong in (
        {"notice_from": "2008-01-01"},
        {"state": "ZZ"},
        {"notice_from": "2026-12-02", **to},
        {"min_employees": 0},
        {"company": "Birch"},
    ):
        with pytest.raises(ValidationError):
            options(wrong)


async def test_pin_old_fields_and_marks_stay(settings: Settings) -> None:
    result = await call_adapter(
        adapter(settings, joblink), "layoffs.search", {**WINDOW, "states": ["KS"]}
    )
    (notice,) = result.data["notices"]
    assert notice["notice_link"].endswith("/search/warn_lookups/1")
    assert "KS" in result.data["covered_states"]
    (event,) = result.primitives
    assert event.identifiers["state"] == "KS"
    assert {"statutory", "warn_notice", "ks"} <= set(event.labels)


async def test_pin_a_call_without_dates_says_what_it_left_out(settings: Settings) -> None:
    handler = answers({"listings-": texas()})
    options = {"states": ["TX"], "notice_to": "2026-12-20"}
    result = await call_adapter(adapter(settings, handler), "layoffs.search", options)
    assert "as no notice_from was given" in result.data["note"]
    result = await call_adapter(
        adapter(settings, handler), "layoffs.search", {**WINDOW, "states": ["TX"]}
    )
    assert "as no notice_from was given" not in result.data["note"]


async def test_pin_x5_a_state_that_failed_makes_the_answer_partial(settings: Settings) -> None:
    result = await call_adapter(
        adapter(settings, joblink), "layoffs.search", {**WINDOW, "states": ["KS", "TX"]}
    )
    assert result.partial is True and result.data["returned_count"] == 1


OLD_LAYOFFS, OLD_STATES = "layoff-notices:notices.search", "layoff-notices:states.list"


async def test_pin_the_old_provider_answers_with_its_old_fields(settings: Settings) -> None:
    book = texas(
        ["2026-03-02", "Birch Mills", "Dallas", "x", 140, "2026-05-01", "2026-03-03", "Irving"],
        ["2026-04-02", "Oak Freight", "Harris", "x", 90, "2026-05-01", "2026-04-03", "Houston"],
    )
    handler = answers({"listings-2026": book})
    window = WINDOW
    found = await call(settings, handler, OLD_LAYOFFS, states=["Texas"], limit=1, **window)
    (row,) = found.data["notices"]
    assert (row["company"], row["workers"], row["notice_date"]) == (
        "Oak Freight",
        90,
        "2026-04-02",
    )
    assert "employees_affected" not in row
    assert found.data["count"] == 1 and found.page.next_cursor == "1"
    (event,) = found.primitives
    assert event.provider == "layoff-notices" and event.id.startswith("layoff-notices:")
    # Notes name the fields and options of the operation that was called.
    assert "employees_affected" not in found.data["note"]
    assert (found.data["states_read"], found.data["total"]) == (["TX"], 2)
    big = await call(settings, handler, OLD_LAYOFFS, states=["TX"], min_workers=100, **window)
    assert [one["company"] for one in big.data["notices"]] == ["Birch Mills"]
    states = await call(settings, handler, OLD_STATES)
    assert {one["state"] for one in states.data["states"]} >= {"Texas", "Kansas"}
