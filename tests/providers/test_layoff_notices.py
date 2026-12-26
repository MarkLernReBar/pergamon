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
from openpyxl import Workbook
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import layoff_notices, layoff_readers
from pergamon.providers.layoff_notices import LayoffNoticesAdapter
from pergamon.providers.layoff_readers import NOT_READ, STATES, build, by_columns, days


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0)
    monkeypatch.setattr(layoff_notices, "_GAP", 0)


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


def adapter(settings: Settings, handler: Any) -> LayoffNoticesAdapter:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return LayoffNoticesAdapter(settings, http)


async def search(settings: Settings, handler: Any, **options: Any) -> dict[str, Any]:
    found = await call_adapter(adapter(settings, handler), "notices.search", {**WINDOW, **options})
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
    assert build("WI", {"company": "Birch Mills", "notice": "N/A"}, "u") is None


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
    assert data["total"] == 2
    first, second = data["notices"]
    assert first["company"] == "Oak Freight"
    assert "long before the notice" in first["check"]
    assert second == {
        "company": "Birch Mills, Inc.",
        "state": "TX",
        "address": None,
        "city": "Irving",
        "county": "Dallas",
        "workers": 140,
        "notice_date": "2026-03-02",
        "effective_date": "2026-05-01",
        "action": None,
        "list_url": STATES["TX"].page,
        "received_date": "2026-03-03",
    }
    for options, names in (
        ({"company": "birch mills"}, ["Birch Mills, Inc."]),
        ({"company": "BirchMills"}, ["Birch Mills, Inc."]),
        ({"company": "Birch Foods"}, []),
        ({"place": "houston"}, ["Oak Freight"]),
        ({"min_workers": 100}, ["Birch Mills, Inc."]),
        ({"effective_from": "2026-01-01"}, ["Birch Mills, Inc."]),
        ({"effective_to": "2025-12-31"}, ["Oak Freight"]),
        ({"limit": 1, "offset": 1}, ["Birch Mills, Inc."]),
    ):
        data = await search(settings, handler, states=["TX"], **options)
        assert [n["company"] for n in data["notices"]] == names, options


async def test_a_missing_new_year_is_named_and_a_missing_list_is_an_error(
    settings: Settings,
) -> None:
    book = texas(["2025-12-20", "Birch Mills", "Dallas", "x", 1, "2026-02-01", "", "Irving"])
    found = await call_adapter(
        adapter(settings, answers({"listings-2025": book})),
        "notices.search",
        {"states": ["TX"], "notice_from": "2025-12-01", "notice_to": "2026-01-05"},
    )
    assert found.data["total"] == 1
    assert "TX had no list for 2026" in found.data["note"]
    with pytest.raises(UpstreamError):
        await search(settings, answers({}), states=["TX"])


async def test_a_state_that_fails_is_named_beside_the_others(settings: Settings) -> None:
    book = texas(["2026-03-02", "Birch Mills", "Dallas", "x", 140, "2026-05-01", "", "Irving"])
    handler = answers({"listings-2026": book, "warn-notices/": "<p>Moved</p>"})
    data = await search(settings, handler, states=["TX", "VA", "MN"])
    assert data["states_read"] == ["TX"]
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
    assert data["states_read"] == ["TX"]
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
    assert notice["city"] == "Salem, VA"
    assert notice["action"] == "closure"
    assert notice["notice_link"] == "https://virginiaworks.gov/files/birch.pdf"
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
    assert rows["Elm Foods"]["workers"] is None
    assert rows["Elm Foods"]["workers_as_written"] == "240 (Newark), 41 (Camden)"
    assert (rows["Ash Labs"]["city"], rows["Ash Labs"]["workers"]) == ("Atlantic City", 77)
    # The largest number counts for the filter.
    data = await search(settings, answers({"2026_WARN": file}), states=["NJ"], min_workers=200)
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
    assert [(n["company"], n["workers"]) for n in data["notices"]] == [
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
    assert (notice["county"], notice["workers"], notice["notice_month"]) == ("York", 107, "2026-03")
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
    assert (notice["workers"], notice["address"]) == (75, "9 Mill Rd, Topeka")
    assert notice["notice_link"].endswith("/search/warn_lookups/1")
    data = await search(settings, joblink, states=["KS"], min_workers=100)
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
    assert (notice["received_date"], notice["county"], notice["workers"]) == (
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
    assert layoff_readers.PROVIDER == LayoffNoticesAdapter.provider_id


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
    assert seen(data, "company", "city", "county", "workers", "received_date", "action") == [
        ("Birch Mills", "Marion", "Marion", 150, "2026-03-02", "closure")
    ]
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
    assert seen(data, "workers", "notice_date", "action", "is_update") == [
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
    assert seen(data, "company", "address", "workers", "industry") == [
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
    assert seen(data, "company", "city", "workers", "effective_date") == [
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
    assert sorted(seen(data, "workers", "action", "effective_date")) == [
        (workers, "closure", "2026-05-01") for workers in (2025, 2026, 2026, 2027)
    ]
    for body in ({"blobItems": []}, {"totalPages": 1, "blobItems": [letter(2020)]}):
        with pytest.raises(UpstreamError, match="Connecticut has changed"):
            await search(settings, answers({"ct.gov": body}), states=["CT"])
