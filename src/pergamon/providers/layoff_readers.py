"""Layoff notices under the federal WARN Act, read from the list that each state publishes.

Every state chooses its own form: a table on a page, a workbook, a CSV file, a PDF or a search
page. A reader turns one of them into ``Notice`` rows with the same fields. A reader raises when the
list no longer looks as expected, so a changed page is never an empty answer.

Some lists name the person who signed the notice. That name, phone and email are never read.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from time import monotonic
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from bs4.element import Tag
from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import JsonValue
from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_unread
from pergamon.providers.utils import if_read

PROVIDER = "warn-notices"
_PAGES = 12  # The most pages of one list that is split over many.
_MONTHS = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.IGNORECASE)
_MONTH = {m: n for n, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_NAMED = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2},? ?20\d\d"
_DATE = re.compile(
    rf"\b(?:20\d\d-\d\d-\d\d|\d{{1,2}}[/-]\d{{1,2}}[/-](?:19|20)?\d\d|{_NAMED})\b", re.IGNORECASE
)


@dataclass(slots=True)
class Notice:
    state: str
    company: str
    address: str | None = None
    city: str | None = None
    county: str | None = None
    workers: int | None = None
    workers_text: str | None = None
    notice_date: date | None = None
    received_date: date | None = None
    posted_month: str | None = None  # Some states give no day.
    effective_date: date | None = None
    effective_until: date | None = None
    effective_text: str | None = None
    action: str | None = None
    action_text: str | None = None
    is_update: bool = False
    reason: str | None = None
    industry: str | None = None
    number: str | None = None
    link: str | None = None
    list_url: str = ""
    detail: str | None = None  # A page with the number, site or date that the list leaves out.

    def dated(self) -> tuple[date, date] | None:
        """The first and last day this notice may have been given to the state."""
        day = self.notice_date or self.received_date
        if day:
            return day, day
        if self.posted_month:
            first = date.fromisoformat(f"{self.posted_month}-01")
            following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
            return first, date.fromordinal(following.toordinal() - 1)
        return None


@dataclass(slots=True)
class Listing:
    notices: list[Notice]
    urls: list[str]
    unread: int = 0  # Rows with no company name or no date that can be read.
    note: str | None = None
    undated: list[Notice] = field(default_factory=list)  # The unread rows that name a company.


# Values


def clean(value: object) -> str:
    if isinstance(value, datetime):
        value = value.date()
    text = "" if value is None else str(value)
    return " ".join(text.replace("\u200b", "").split())


def day(text: str) -> date | None:
    """The first full date in a text, or nothing."""
    return next(iter(days(text)), None)


def days(text: str) -> list[date]:
    found = []
    for match in _DATE.finditer(text):
        raw = match[0]
        try:
            if re.match(r"20\d\d-", raw):
                found.append(date.fromisoformat(raw))
            elif raw[0].isdigit():
                month, number, year = (int(part) for part in re.split(r"[/-]", raw))
                found.append(
                    date(
                        year + 2000 if year < 80 else year + 1900 if year < 100 else year,
                        month,
                        number,
                    )
                )
            else:
                number, year = (int(part) for part in re.findall(r"\d+", raw))
                found.append(date(year, _MONTH[raw[:3].casefold()], number))
        except ValueError:
            continue  # 2/30/2026 is a slip of the pen.
    return found


def _workers(text: str) -> tuple[int | None, str | None]:
    """The number of workers when the list gives one number, else only its own words."""
    numbers = re.findall(r"\d[\d,]*", text)
    if len(numbers) != 1 or re.search(r"\b(?:up to|over|at least|approx\w*|more)\b|~", text, re.I):
        return None, text or None
    count = int(numbers[0].replace(",", ""))
    return count, None if re.fullmatch(r"[\d,]+", text) else text


_CLOSES = re.compile(r"\bclos(?:e|es|ing|ure|ures)\b|\bshut ?down\b|^cl$|^yes\b", re.I)
_REDUCES = re.compile(r"\blay ?-?offs?\b|\breductions?\b|^(?:lo|wr|ls|rif|no)$", re.I)


_BLANK = re.compile(
    r"(?:n/?a|unknown|none|tbd|not (?:reported|listed|specified|provided))\.?", re.I
)


def _action(text: str) -> str | None:
    if text.startswith("Update:"):  # It names what changed and not the kind of notice.
        return None
    closes, reduces = bool(_CLOSES.search(text)), bool(_REDUCES.search(text))
    if closes == reduces:
        return "closure or layoff" if closes else None
    return "closure" if closes else "layoff"


def build(state: str, raw: Mapping[str, str], url: str) -> Notice | None:
    """One notice from the texts of a row, or nothing when it names no company."""
    raw = {name: "" if _BLANK.fullmatch(text) else text for name, text in raw.items()}
    named = raw.get("company", "")
    company = re.sub(r"^update \d+ ?[-\u2013] ?|[- ]*\(?revised\b.*$", "", named, flags=re.I)
    if not re.search(r"\w", company):
        return None
    effective = days(f"{raw.get('effective', '')} {raw.get('until', '')}")
    number, words = _workers(raw.get("workers", ""))
    said = raw.get("effective", "")
    notice = Notice(
        state=state,
        company=company,
        address=raw.get("address") or None,
        city=raw.get("city") or None,
        county=raw.get("county") or None,
        workers=number,
        workers_text=words,
        notice_date=day(raw.get("notice", "")),
        received_date=day(raw.get("received", "")),
        posted_month=raw.get("month") or None,
        effective_date=effective[0] if effective else None,
        effective_until=max(effective) if len(set(effective)) > 1 else None,
        effective_text=said if said and (not effective or len(effective) > 2) else None,
        action=_action(raw.get("action", "")),
        action_text=raw.get("action") or None,
        is_update=company != named or raw.get("action", "").startswith("Update:"),
        reason=raw.get("reason") or None,
        industry=raw.get("industry") or None,
        number=raw.get("number") or None,
        link=raw.get("link") or None,
        list_url=url,
        detail=raw.get("detail") or None,
    )
    return notice


# Rows from tables, files and pages

Row = dict[str, str]


def _changed(state: str, what: str) -> UpstreamError:
    known = STATES.get(state)
    return UpstreamError(
        f"The layoff list of {known.name if known else state} has changed. {what}. This is not "
        "evidence of no notices"
    )


def _header(text: str) -> str:
    return re.sub(r"[^a-z0-9#]+", " ", text.casefold()).strip()


def by_columns(
    state: str,
    rows: Iterable[Sequence[str]],
    columns: Mapping[str, str],
    links: Sequence[str | None] = (),
) -> list[Row]:
    """Rows under the first line that has every column. ``columns`` maps a field to a heading.

    A heading that changes from file to file is given in each form, with | between them.
    """
    lines = list(rows)
    wanted = {name: [*map(_header, forms.split("|"))] for name, forms in columns.items()}
    for number, line in enumerate(lines):
        headings = [_header(cell) for cell in line]
        places = {
            name: headings.index(form)
            for name, forms in wanted.items()
            for form in forms
            if form in headings
        }
        if places.keys() != wanted.keys():
            continue
        found = []
        for place, cells in enumerate(lines[number + 1 :], number + 1):
            if [_header(cell) for cell in cells] == headings or not any(cells):
                continue
            row = {name: cells[at] if at < len(cells) else "" for name, at in places.items()}
            if place < len(links) and (link := links[place]):
                row["link"] = link
            found.append(row)
        return found
    missing = ", ".join(columns.values())
    raise _changed(state, f"No table has the columns {missing}")


def _cells(line: Tag) -> list[str]:
    return [clean(cell.get_text(" ")) for cell in line.find_all(["td", "th"], recursive=False)]


def html_rows(state: str, page: HttpResult, columns: Mapping[str, str]) -> list[Row]:
    """Rows of every table on a page that has the asked columns."""
    soup = BeautifulSoup(page.text, "html.parser")
    found: list[Row] = []
    seen = False
    for table in soup.find_all("table"):
        lines = [line for line in table.find_all("tr") if line.find_parent("table") is table]
        links = []
        for line in lines:
            anchor = line.find("a", href=re.compile(r"\.pdf|download", re.I))
            links.append(urljoin(page.url, str(anchor["href"])) if anchor else None)
        try:
            found += by_columns(state, map(_cells, lines), columns, links)
            seen = True
        except UpstreamError:
            continue
    if not seen:
        raise _changed(state, f"No table has the columns {', '.join(columns.values())}")
    return found


_WIDEST = 100


def sheet_rows(
    state: str,
    content: bytes,
    columns: Mapping[str, str],
    sheets: str = ".",
    read: Callable[[object], str] = clean,
) -> list[Row]:
    try:
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises many kinds for a file that is no workbook
        raise _changed(state, "The file is not a workbook") from exc
    found: list[Row] = []
    named = [sheet for sheet in book.worksheets if re.search(sheets, sheet.title)]
    if not named:
        raise _changed(state, "The workbook has no sheet with notices")
    for sheet in named:
        # One state's sheet has 16,000 empty columns.
        cells = sheet.iter_rows(max_col=_WIDEST, values_only=True)
        lines = [[read(cell) for cell in line] for line in cells]
        found += by_columns(state, lines, columns)
    return found


@dataclass(frozen=True, slots=True)
class _Piece:
    page: int
    x: float
    text: str


def pdf_pieces(state: str, content: bytes) -> list[_Piece]:
    """Text pieces of a PDF in the order they were written, with their left edge."""
    found: list[_Piece] = []

    def visit(number: int, text: str, cm: list[float], tm: list[float], *_: object) -> None:
        if text.strip():
            x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
            found.append(_Piece(number, x, text.strip("\r\n")))

    try:
        for number, page in enumerate(PdfReader(io.BytesIO(content)).pages):
            page.extract_text(visitor_text=partial(visit, number))
    except (PyPdfError, ValueError, KeyError) as exc:
        raise _changed(state, "The file is not a readable PDF") from exc
    if not found:
        raise _changed(state, "The PDF has no text")
    return found


def pdf_rows(
    state: str,
    content: bytes,
    edges: Sequence[tuple[str, float]],
    after: str,
    stop: str,
) -> list[Row]:
    """Cells of a PDF table. A step back to an earlier column after the last one starts a row.

    ``edges`` gives each column with its left edge. ``after`` is the last heading and ``stop``
    matches lines outside the table, such as a page number.
    """
    pieces = pdf_pieces(state, content)
    start = next((n for n, piece in enumerate(pieces, 1) if re.search(after, piece.text)), None)
    if start is None:
        raise _changed(state, f"The PDF has no heading {after}")
    names = [name for name, _ in edges]
    rows: list[Row] = []
    row: Row = {}
    last = -1
    for piece in pieces[start:]:
        if re.search(stop, piece.text.strip()):
            continue
        place = max((n for n, (_, x) in enumerate(edges) if piece.x >= x), default=0)
        if place < last and names[-1] in row and place <= 1:
            rows.append(row)
            row = {}
        last = place
        row[names[place]] = f"{row.get(names[place], '')} {piece.text}"
    if row:
        rows.append(row)
    return [{name: clean(text) for name, text in each.items()} for each in rows]


# States

Read = Callable[[HttpGateway, date, date], Awaitable[Listing]]


@dataclass(frozen=True, slots=True)
class State:
    code: str
    name: str
    page: str
    read: Read
    gives: str
    note: str = ""
    hosts: tuple[str, ...] = field(default=())


async def fetch(http: HttpGateway, url: str, *, large: bool = False, **options: Any) -> HttpResult:
    host = urlsplit(url).hostname or ""
    result = await http.get(
        url,
        allowed_hosts=(host,),
        timeout_seconds=45,
        max_bytes=20_000_000 if large else None,
        **options,
    )
    ensure_success(result, provider=PROVIDER)
    head = result.text[:3000] if len(result.content) < 5000 else ""
    if "_Incapsula_Resource" in head or "Request Rejected" in head:
        raise UpstreamError(f"{host} answered with a bot check, so its list was not read")
    return result


def _listing(
    state: str, pages: Iterable[tuple[str, list[Row]]], note: str | None = None
) -> Listing:
    found = Listing([], [], note=note)
    for url, rows in pages:
        found.urls.append(url)
        for row in rows:
            built = build(state, row, url)
            if built and built.dated():
                found.notices.append(built)
            elif row.get("company"):
                found.unread += 1
                found.undated += [built] if built else []
    if found.unread > len(found.notices):
        raise _changed(state, f"{found.unread} of its rows have no date that can be read")
    return found


def _whole_page(state: str, url: str, columns: Mapping[str, str]) -> Read:
    """One page that holds every notice."""

    async def read(http: HttpGateway, start: date, end: date) -> Listing:
        page = await fetch(http, url, large=True)
        return _listing(state, [(url, html_rows(state, page, columns))])

    return read


def _by_year(
    state: str, address: Callable[[int], str], parse: Callable[[HttpResult, int], list[Row]]
) -> Read:
    """One page or file for each year, from the newest to the oldest one that exists."""

    async def read(http: HttpGateway, start: date, end: date) -> Listing:
        pages: list[tuple[str, list[Row]]] = []
        notes = []
        seen: set[frozenset[tuple[str, str]]] = set()
        for year in range(end.year, start.year - 1, -1):
            try:
                result = await fetch(http, address(year), large=True)
                rows = parse(result, year)
            except UpstreamError as exc:
                if exc.upstream_status != 404 and pages:
                    note_unread()
                    notes.append(f"The list of {state} for {year} could not be read just now.")
                    continue
                if exc.upstream_status != 404 or (year == start.year and not pages):
                    raise
                if pages:
                    notes.append(f"{state} has no list for years before {year + 1}.")
                    break
                # The list of a new year appears with its first notice.
                notes.append(f"{state} had no list for {year}.")
                continue
            # The file of a year can repeat all rows of the year before.
            pages.append((result.url, [r for r in rows if frozenset(r.items()) not in seen]))
            seen.update(frozenset(row.items()) for row in rows)
        return _listing(state, pages, " ".join(notes) or None)

    return read


def _this_year() -> int:
    return date.today().year


# California, Montana, Rhode Island and Texas publish workbooks.

_CA = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/warn_report1.xlsx"


def _gaps(cell: object) -> str:
    return clean(re.sub(r" {2,}", " | ", cell) if isinstance(cell, str) else cell)


async def _california(http: HttpGateway, start: date, end: date) -> Listing:
    """An address has two spaces between the street and the city."""
    result = await fetch(http, _CA, large=True)
    rows = sheet_rows(
        "California",
        result.content,
        {
            "county": "County/Parish",
            "notice": "Notice Date",
            "received": "Processed Date",
            "effective": "Effective Date",
            "company": "Company",
            "action": "Layoff/Closure",
            "workers": "No. Of Employees",
            "address": "Address",
            "industry": "Related Industry",
        },
        r"^Detailed WARN",
        _gaps,
    )
    for row in rows:
        city = re.search(r"\| ([^|\d]+?),? CA\b(?: \d{5}[\d-]*)?$", row["address"])
        row |= {name: clean(text.replace("|", " ")) for name, text in row.items()}
        row["city"] = city[1] if city else ""
        row["industry"] = re.sub(r"^[\d-]+ ", "", row["industry"])
    found = _listing("CA", [(_CA, rows)])
    first = min((n.received_date for n in found.notices if n.received_date), default=None)
    if first and start < first:
        found.note = (
            f"The California workbook starts on {first.isoformat()}. The state posts older years "
            "as PDF files, which are not read."
        )
    return found


_TX = "https://www.twc.texas.gov/sites/default/files/oei/docs/warn-act-listings-{}-twc.xlsx"
_TX_COLUMNS = {
    "notice": "NOTICE_DATE",
    "company": "JOB_SITE_NAME",
    "county": "COUNTY_NAME",
    "workers": "TOTAL_LAYOFF_NUMBER",
    "effective": "LayOff_Date",
    "received": "WFDD_RECEIVED_DATE",
    "city": "CITY_NAME",
}


_TX_DATA = "https://data.texas.gov/resource/8w53-c4f6.json"
_TX_FIRST = date(2020, 1, 1)


async def _texas(http: HttpGateway, start: date, end: date) -> Listing:
    """The files of the commission are ahead of its open data table, which goes back to 2019."""
    read = _by_year("TX", _TX.format, lambda r, _: sheet_rows("Texas", r.content, _TX_COLUMNS))
    if end < _TX_FIRST:
        return await _texas_table(http, start, end)
    try:
        found = await read(http, max(start, _TX_FIRST), end)
    except UpstreamError:
        note_unread()  # The table is behind the files.
        found = await _texas_table(http, start, end)
        found.note = "The Texas files did not open, so the state's open data table was read."
        return found
    if start < _TX_FIRST:
        older = await if_read(_texas_table(http, start, date(2019, 12, 31)))
        if older:
            found.notices += older.notices
            found.urls += older.urls
        else:
            said = "The Texas notices before 2020 could not be read just now."
            found.note = f"{found.note} {said}" if found.note else said
    return found


async def _texas_table(http: HttpGateway, start: date, end: date) -> Listing:
    result = await fetch(
        http,
        _TX_DATA,
        large=True,
        params={
            "$where": f"notice_date between '{start}T00:00:00' and '{end}T23:59:59'",
            "$order": "notice_date DESC",
            "$limit": 10_000,
        },
    )
    body = result.json()
    if not isinstance(body, list) or not all(
        isinstance(row, dict) and "job_site_name" in row for row in body
    ):
        raise _changed("TX", "Its open data table has no rows of the known kind")
    rows = [
        {
            field: clean(row.get(name.casefold())).partition("T00:")[0]
            for field, name in _TX_COLUMNS.items()
        }
        for row in body
        if isinstance(row, dict)
    ]
    return _listing("TX", [(_TX_DATA, rows)])


async def _linked_file(http: HttpGateway, state: str, page_url: str, pattern: str) -> HttpResult:
    """A file whose address changes with each update, found on the state's page."""
    page = await fetch(http, page_url, large=True)
    link = BeautifulSoup(page.text, "html.parser").find("a", href=re.compile(pattern, re.I))
    if link is None:
        raise _changed(state, "The page no longer links to the file")
    target = urljoin(page.url, str(link["href"]))
    if urlsplit(target).hostname != urlsplit(page.url).hostname:
        raise _changed(state, "The file has moved to another site")
    return await fetch(http, target, large=True)


_MT = "https://wsd.dli.mt.gov/wioa/related-links/warn-notice-page"


async def _montana(http: HttpGateway, start: date, end: date) -> Listing:
    file = await _linked_file(http, "Montana", _MT, r"warn-notices.*\.xlsx")
    columns = {
        "notice": "Date of Notice",
        "company": "Name of Company",
        "county": "County",
        "industry": "Industry",
        "effective": "Date of Impact",
        "workers": "Number of Employees Affected",
    }
    return _listing("MT", [(file.url, sheet_rows("Montana", file.content, columns))])


_RI = "https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn"


async def _rhode_island(http: HttpGateway, start: date, end: date) -> Listing:
    file = await _linked_file(http, "Rhode Island", _RI, r"warn.*\.xlsx")
    columns = {
        "notice": "WARN Date",
        "received": "Date Received",
        "company": "Company Name",
        "city": "Location of Layoffs",
        "workers": "Number Affected",
        "effective": "Effective Date",
        "action": "Closing Yes/No",
    }
    return _listing(
        "RI", [(file.url, sheet_rows("Rhode Island", file.content, columns, r"^20\d\d$"))]
    )


_IL = "https://www.illinoisworknet.com/LayoffRecovery/Pages/ArchivedWARNReports.aspx"


async def _illinois(http: HttpGateway, start: date, end: date) -> Listing:
    """One workbook a month. The archive page names the month of each."""
    page = await fetch(http, _IL, large=True)
    months: dict[str, str] = {}
    for anchor in BeautifulSoup(page.text, "html.parser").find_all("a", href=True):
        month = _MONTHS.search(anchor.get_text())
        year = re.search(r"\b20\d\d\b", anchor.get_text())
        file = re.search(r"(/DownloadPrint/[^&]+\.xlsx)", str(anchor["href"]))
        if month and year and file:
            key = f"{year[0]}-{_MONTH[month[1][:3].casefold()]:02d}"
            months.setdefault(key, urljoin(page.url, file[1]))
    if not months:
        raise _changed("Illinois", "The archive page links to no monthly workbook")
    columns = {
        "company": "COMPANY NAME:",
        "address": "COMPANY ADDRESS:",
        "city": "CITY, STATE, ZIP:",
        "action": "TYPE OF EVENT:",
        "received": "WARN RECEIVED DATE:",
        "effective": "FIRST LAYOFF DATE:",
        "until": "ENDING LAYOFF DATE:",
        "workers": "WORKERS AFFECTED:",
        "reason": "EVENT CAUSES:",
        "county": "COUNTY:",
        "industry": "TYPE OF COMPANY:",
    }
    asked = [k for k in sorted(months, reverse=True) if f"{start:%Y-%m}" <= k <= f"{end:%Y-%m}"]
    pages = []
    for key in asked[:_PAGES]:
        file_ = await fetch(http, months[key], large=True)
        pages.append((file_.url, sheet_rows("Illinois", file_.content, columns)))
    newest = max(months)
    note = f"Illinois publishes one file a month. The newest is for {newest}."
    if len(asked) > _PAGES:
        note += f" Months before {asked[_PAGES - 1]} were not read."
    return _listing("IL", pages, note)


# New York shows its list in Tableau, which offers the table behind a view as a CSV file.

_NY = (
    "https://public.tableau.com/views/WorkerAdjustmentRetrainingNotificationWARN/WARN.csv"
    "?:showVizHome=no"
)


async def _new_york(http: HttpGateway, start: date, end: date) -> Listing:
    result = await fetch(http, _NY, large=True)
    rows = by_columns(
        "New York",
        [[clean(cell) for cell in line] for line in _csv(result)],
        {
            "company": "Business Legal Name",
            "effective": "Date Layoff/Closure Starts",
            "notice": "Date of WARN Notice",
            "received": "Date Posted",
            "address": "Impacted Site Address",
            "county": "Impacted Site County",
            "action": "Layoff or Closure?",
            "reason": "Reason for Layoff/Closure",
            "workers": "Number of Affected Workers",
        },
    )
    found = _listing("NY", [(_NY, rows)])
    first = min((n.notice_date for n in found.notices if n.notice_date), default=None)
    if first and start < first:
        found.note = f"The New York dashboard shows notices dated {first.isoformat()} or later."
    return found


def _csv(result: HttpResult) -> list[list[str]]:
    return list(csv.reader(io.StringIO(result.content.decode("utf-8-sig", errors="replace"))))


# Florida, Oregon and Washington split their lists over pages.


_FL_SECONDS = 15.0
_FL = "https://reactwarn.floridajobs.org/WarnList/Records?year={}&page={}"
_FL_COLUMNS = {
    "company": "Company Name",
    "notice": "State Notification Date",
    "effective": "Layoff Date",
    "workers": "Employees Affected",
    "industry": "Industry",
}


def _florida_rows(page: HttpResult) -> list[Row]:
    """The name is bold and the address follows it in the same cell."""
    soup = BeautifulSoup(page.text, "html.parser")
    names = {
        clean(bold.parent.get_text(" ")): clean(bold.get_text(" "))
        for bold in soup.select("table tr td:first-child b")
        if bold.parent
    }
    kept = []
    for row in html_rows("FL", page, _FL_COLUMNS):
        if name := names.get(row["company"]):  # The line with page numbers has none.
            row["address"] = row["company"].removeprefix(name).strip()
            row["company"] = name
            kept.append(row)
    return kept


async def _florida(http: HttpGateway, start: date, end: date) -> Listing:
    """The site takes 15 seconds for a page, so the pages are asked for side by side.

    Older years are left out by name when the newer ones took too long.
    """
    begun = monotonic()
    gate = asyncio.Semaphore(3)

    async def one(year: int, number: int) -> tuple[HttpResult, list[Row]]:
        async with gate:
            page = await fetch(http, _FL.format(year, number))
        return page, _florida_rows(page)

    async def whole(year: int) -> list[tuple[HttpResult, list[Row]]]:
        first = await one(year, 1)
        dates = [d for row in first[1] if (d := day(row["notice"]))]
        numbers = [
            int(n) for n in re.findall(r"WarnList/Records\?[^\"']*page=(\d+)", first[0].text)
        ]
        last = min(max(numbers, default=1), _PAGES)
        if dates and min(dates) < start:
            return [first]
        return [first, *await asyncio.gather(*(one(year, n) for n in range(2, last + 1)))]

    pages: list[tuple[str, list[Row]]] = []
    note = None
    for year in range(end.year, start.year - 1, -1):
        if pages and monotonic() - begun > _FL_SECONDS:
            note = (
                f"Florida's site is slow, so its notices before {year + 1} were not read. "
                "Search Florida for those years alone."
            )
            break
        try:
            pages += [(page.url, rows) for page, rows in await whole(year)]
        except UpstreamError:
            if not pages:
                raise
            note_unread()
            note = f"Florida's list for {year} could not be read just now."
    return _listing("FL", pages, note)


async def _oregon(http: HttpGateway, start: date, end: date) -> Listing:
    columns = {
        "number": "Track #",
        "notice": "Notification Date",
        "action": "Layoff Type",
        "workers": "Count",
        "company": "Employer",
        "city": "City",
    }
    pages = []
    for number in range(1, _PAGES + 1):
        url = f"https://ccwd.hecc.oregon.gov/Layoff/WARN?page={number}"
        page = await fetch(http, url)
        rows = html_rows("Oregon", page, columns)
        pages.append((page.url, rows))
        dates = [d for row in rows if (d := day(row["notice"]))]
        if not dates or min(dates) < start:
            return _listing("OR", pages)
    return _listing("OR", pages, f"Only the newest {_PAGES} pages were read for Oregon.")


_WA = "https://fortress.wa.gov/esd/file/warn/Public/SearchWARN.aspx"


async def _washington(http: HttpGateway, start: date, end: date) -> Listing:
    """The next page needs the hidden fields of the one before."""
    columns = {
        "company": "Company",
        "city": "Location",
        "effective": "Layoff Start Date",
        "workers": "# of Workers",
        "action": "Closure Layoff",
        "received": "Received Date",
    }
    page = await fetch(http, _WA)
    pages = []
    note = None
    for number in range(2, _PAGES + 2):
        rows = html_rows("Washington", page, columns)
        # The table ends with a line of page numbers.
        rows = [row for row in rows if day(row["received"])]
        pages.append((_WA, rows))
        dates = [d for row in rows if (d := day(row["received"]))]
        soup = BeautifulSoup(page.text, "html.parser")
        if not dates or min(dates) < start or f"Page${number}" not in page.text:
            break
        if number > _PAGES:
            note = f"Only the newest {_PAGES} pages were read for Washington."
            break
        form = {
            str(each["name"]): str(each.get("value") or "")
            for each in soup.find_all("input", attrs={"type": "hidden", "name": True})
        }
        form |= {"__EVENTTARGET": "ucPSW$gvMain", "__EVENTARGUMENT": f"Page${number}"}
        page = await http.post_form(
            _WA, allowed_hosts=("fortress.wa.gov",), form=form, timeout_seconds=45
        )
        ensure_success(page, provider=PROVIDER)
    found = _listing("WA", pages, note)
    found.urls = [_WA]
    return found


# Georgia and the JobLink states give the site and the number on a page for each notice.

_GA = "https://www.tcsg.edu/warn-public-view/"


async def _georgia(http: HttpGateway, start: date, end: date) -> Listing:
    """The page asks its own site for the rows, with a key that it carries."""
    page = await fetch(http, _GA, large=True)
    match = re.search(r'"ajax":(\{"url".*?\}\}\}?),"stateKey"', page.text, re.S)
    try:
        data = json.loads(match[1])["data"] if match else {}
    except (ValueError, KeyError) as exc:
        raise _changed("Georgia", "The page no longer says how to ask for its rows") from exc
    if not data:
        raise _changed("Georgia", "The page no longer says how to ask for its rows")
    form = {"draw": "1", "start": "0", "length": "200"}
    form |= {"order[0][column]": "4", "order[0][dir]": "desc"}
    _flatten("", data, form)
    result = await http.post_form(
        "https://www.tcsg.edu/wp-admin/admin-ajax.php",
        allowed_hosts=("www.tcsg.edu",),
        form=form,
        timeout_seconds=45,
    )
    ensure_success(result, provider=PROVIDER)
    reply = result.json()
    lines = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(lines, list):
        raise _changed("Georgia", "The reply has no rows")
    rows = []
    for line in lines:
        cells = line if isinstance(line, dict) else {}
        number = BeautifulSoup(str(cells.get("0") or ""), "html.parser")
        link = number.find("a", href=True)
        rows.append(
            {
                "number": clean(number.get_text()),
                "company": clean(
                    BeautifulSoup(str(cells.get("1") or ""), "html.parser").get_text()
                ),
                "received": clean(cells.get("2")),
                "workers": clean(cells.get("3")),
                "detail": str(link["href"]) if link else "",
            }
        )
    total = reply.get("recordsTotal") if isinstance(reply, dict) else None
    if not rows and total:
        raise _changed("Georgia", "The reply has no rows")
    found = _listing("GA", [(_GA, rows)])
    dates = [n.received_date for n in found.notices if n.received_date]
    if isinstance(total, int) and total > len(rows) and dates and min(dates) > start:
        found.note = f"Georgia rows before {min(dates).isoformat()} were not read."
    return found


def _flatten(prefix: str, value: Any, form: dict[str, str]) -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            _flatten(f"{prefix}[{key}]" if prefix else str(key), inner, form)
    elif isinstance(value, bool):
        form[prefix] = str(value).lower()
    else:
        form[prefix] = "" if value is None else str(value)


_JOBLINK = {
    "AZ": "www.azjobconnection.gov",
    "AR": "www.arjoblink.arkansas.gov",
    "DE": "joblink.delaware.gov",
    "KS": "www.kansasworks.com",
    "ME": "joblink.maine.gov",
    "VT": "www.vermontjoblink.com",
}


def _joblink(state: str) -> Read:
    host = _JOBLINK[state]

    async def read(http: HttpGateway, start: date, end: date) -> Listing:
        columns = {"company": "Employer", "city": "City", "notice": "Notice Date", "zip": "ZIP"}
        pages = []
        note = None
        number = 1
        while True:
            page = await fetch(
                http,
                f"https://{host}/search/warn_lookups?page={number}&q%5Bs%5D=notice_on+desc",
            )
            soup = BeautifulSoup(page.text, "html.parser")
            for mark in soup.find_all(string=re.compile("[\u25bc\u25b2]")):
                mark.replace_with(re.sub("[\u25bc\u25b2]", "", str(mark)))
            plain = HttpResult(page.url, 200, {}, str(soup).encode(), "utf-8")
            details = {
                clean(a.get_text()): urljoin(page.url, str(a["href"]))
                for a in soup.find_all("a", href=re.compile(r"/warn_lookups/\d+$"))
            }
            links = [
                urljoin(page.url, str(a["href"]))
                for a in soup.find_all("a", href=re.compile(r"/warn_lookups/\d+$"))
            ]
            if not details:
                if number > 1:
                    break
                raise _changed(state, "The search page lists no notice")
            rows = html_rows(state, plain, columns)
            if len(rows) == len(links):
                for row, link in zip(rows, links, strict=True):
                    row["detail"] = link
            pages.append((page.url, rows))
            dates = [d for row in rows if (d := day(row["notice"]))]
            if len(rows) < 25 or not dates or min(dates) < start:
                break
            number += 1
            if number > _PAGES:
                note = f"Only the newest {_PAGES} pages were read for {state}."
                break
        return _listing(state, pages, note)

    return read


async def open_detail(http: HttpGateway, notice: Notice) -> bool:
    """Add the site, number and date that a list leaves out. Contact people are not read."""
    if not notice.detail:
        return False
    page = await fetch(http, notice.detail)
    soup = BeautifulSoup(page.text, "html.parser")
    raw: Row = {}
    if notice.state == "GA":
        for name, number in (("county", "10"), ("address", "40"), ("effective", "26")):
            raw[name] = _gravity(soup, number)
        raw["action"], raw["workers"] = _gravity(soup, "23"), _gravity(soup, "21")
        raw["address"] = raw["address"] or _gravity(soup, "9")
        if not _gravity(soup, "4"):
            raise _changed("Georgia", "The notice page has no company name")
    else:
        lines = [clean(text) for text in (soup.find("main") or soup).stripped_strings]
        if "Number of Employees Affected" not in lines:
            raise _changed(notice.state, "The notice page has no number of employees")
        at = lines.index("Number of Employees Affected")
        raw["workers"] = lines[at + 1] if re.match(r"\d", (*lines, "", "")[at + 1]) else ""
        if "Address" in lines and "Notice Date" in lines:
            raw["address"] = ", ".join(
                lines[lines.index("Address") + 1 : lines.index("Notice Date")]
            )
    if raw.get("workers"):
        notice.workers, notice.workers_text = _workers(raw["workers"])
    notice.address = raw.get("address") or notice.address
    notice.county = raw.get("county") or notice.county
    notice.effective_date = day(raw.get("effective", "")) or notice.effective_date
    if raw.get("action"):
        notice.action, notice.action_text = _action(raw["action"]), raw["action"]
    notice.link, notice.detail = notice.detail, None
    return True


def _gravity(soup: BeautifulSoup, number: str) -> str:
    cell = soup.select_one(f".gv-field-57-{number}")
    if cell is None:
        return ""
    for label in cell.select(".gv-field-label, a.map-it-link, th"):
        label.decompose()
    return re.sub(r"\s*Map It$", "", clean(cell.get_text(" ")))


# Michigan and Pennsylvania give each notice as a block of labelled lines.

_MI = "https://www.michigan.gov/leo/sxa/search/results/"
_MI_LIST = {
    "s": "{8E97AB1D-D2D4-47F8-8CC4-3F1039C8854F}",
    "itemid": "{BE81F7C2-36A8-4FDE-853C-B05B6E090055}",
    "v": "{1FFFCC21-5151-4A2B-ABFC-F7FE4E5C9783}",
    "o": "Created Date sort,Descending",
}


async def _michigan(http: HttpGateway, start: date, end: date) -> Listing:
    """The list gives no notice date, so the day the state posted it stands in."""
    result = await fetch(http, _MI, large=True, params={**_MI_LIST, "p": 200})
    reply = result.json()
    items = reply.get("Results") if isinstance(reply, dict) else None
    if not isinstance(items, list) or not items:
        raise _changed("Michigan", "The reply has no notices")
    rows = []
    for item in items:
        each: dict[str, JsonValue] = item if isinstance(item, dict) else {}
        soup = BeautifulSoup(str(each.get("Html") or ""), "html.parser")
        title = soup.find("h3")
        labels = {}
        for line in soup.find_all("li"):
            label, _, value = clean(line.get_text(" ")).partition(":")
            labels[_header(label)] = value.strip()
        posted = re.search(r"/searchdata/(\d{4})/(\d\d)/(\d\d)/", str(each.get("Url") or ""))
        rows.append(
            {
                "company": clean(title.get_text(" ")) if title else "",
                "received": "-".join(posted.groups()) if posted else "",
                "address": labels.get("site address") or labels.get("site addresses", ""),
                "county": labels.get("county", ""),
                "action": labels.get("type of company action", ""),
                "reason": labels.get("reason for company action", ""),
                "effective": labels.get("first layoff date") or labels.get("layoff date", ""),
                "until": labels.get("closure date", ""),
                "workers": labels.get("number of jobs impacted", ""),
            }
        )
    found = _listing("MI", [(result.url, rows)], "Michigan gives the day it posted a notice.")
    first = min((n.received_date for n in found.notices if n.received_date), default=None)
    if first is None:
        raise _changed("Michigan", "None of its notices has a company and a date")
    if start < first:
        found.note = f"{found.note} Its list starts on {first.isoformat()}."
    return found


_PA = (
    "https://www.pa.gov/agencies/dli/programs-services/workforce-development-home/"
    "warn-requirements/warn-notices.html"
)
_PA_LABELS = {
    "county": r"COUNT(?:Y|IES)",
    "workers": r"# ?AFFECTED|NUMBER AFFECTED",
    "effective": r"EFFECTIVE DATES?",
    "action": r"CLOSURE (?:OR|/) ?LAYOFF",
}
_PA_NEXT = "|".join(_PA_LABELS.values())


async def _pennsylvania(http: HttpGateway, start: date, end: date) -> Listing:
    """Sections for a year and a month hold one block for each company."""
    page = await fetch(http, _PA, large=True)
    soup = BeautifulSoup(page.text, "html.parser")
    year = month = ""
    rows: list[Row] = []
    for button in soup.select("h2, button.cmp-accordion__button"):
        title = clean(button.get_text(" "))
        if re.fullmatch(r"20\d\d", title):
            year, month = title, ""
        elif re.fullmatch(_MONTHS.pattern, title, re.I):
            month = f"{_MONTH[title[:3].casefold()]:02d}"
        elif year and month:
            panel = soup.find(id=str(button.get("aria-controls")))
            text = clean(panel.get_text(" ")) if panel else ""
            row = {"company": title, "month": f"{year}-{month}"}
            for name, label in _PA_LABELS.items():
                said = re.search(rf"(?:{label}) ?: ?(.*?)(?=(?:{_PA_NEXT}) ?:|$)", text, re.I)
                row[name] = said[1].strip() if said else ""
            row["address"] = re.split(rf"(?:{_PA_NEXT}) ?:", text, maxsplit=1, flags=re.I)[
                0
            ].strip()
            rows.append(row)
    if not any(row.get("workers") for row in rows):
        raise _changed("Pennsylvania", "No notice shows the number affected")
    return _listing("PA", [(page.url, rows)])


# New Jersey, South Carolina and Idaho publish PDF tables.

_NJ = "https://www.nj.gov/labor/assets/PDFs/WARN/{}_WARN_Notice_Archive.pdf"


_OUTSIDE = re.compile(
    r"^(?:Page \d+|\d{4} WARN Notices$|Notice Date$|Layoff/Closure|Impacted$|Address$"
    r"|Month Posted$|Effective Date$|Workforce Affected$"
    r"|For more information|Media Inquiries)"
)


def two_sides(
    state: str, content: bytes, second: str, margin: float, full: re.Pattern[str]
) -> list[tuple[str, str]]:
    """The first cell of each PDF row and the text of the others.

    Only the first column has a dependable left edge, since a full cell runs into the next one.
    ``second`` is the heading of the second column. ``full`` finds a row that is complete, so the
    next piece in the first column starts another row.
    """
    pieces = pdf_pieces(state, content)
    heads = {
        piece.page: number
        for number, piece in enumerate(pieces)
        if number
        and re.match(rf"{second}\b", piece.text.strip())
        and pieces[number - 1].text.strip() == "Company"
    }
    if not heads:
        raise _changed(state, f"The PDF has no heading {second}")
    edge = pieces[min(heads.values())].x - margin
    rows: list[tuple[str, str]] = []
    name = rest = ""
    for number, piece in enumerate(pieces):
        text = piece.text.strip()
        if text.startswith("Total WARN"):  # The sums of South Carolina follow its last row.
            break
        # A page may repeat the headings, and nothing above them is a row.
        if number <= heads.get(piece.page, -1) or _OUTSIDE.search(text):
            continue
        if piece.x < edge:
            if full.search(f"{name} {rest}"):
                rows.append((clean(name), clean(rest)))
                name = rest = ""
            name += f" {text}"
        else:
            rest += f" {text}"
    if clean(name):
        rows.append((clean(name), clean(rest)))
    return rows


_MONTH_NAMES = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
)
_NJ_REST = re.compile(rf"^(?P<city>.*?)\s*\b(?P<month>{_MONTH_NAMES})\b\s*(?P<after>.*)$", re.I)
_PLAIN_NUMBER = re.compile(r"(?<![\d/])\d[\d,]*(?![\d/])")


def new_jersey_rows(content: bytes, year: int) -> list[Row]:
    full = re.compile(rf"\b(?:{_MONTH_NAMES})\b.*\d", re.I)
    lines = two_sides("New Jersey", content, "City", 5, full)
    rows: list[Row] = []
    joined: list[Row] = []
    for name, rest in lines:
        match = _NJ_REST.match(rest)
        row = {"company": name}
        if match is None and (match := _NJ_REST.match(f"{name} {rest}")):
            # The name and the city stand in one piece.
            row["company"] = match["city"]
            joined.append(row)
        elif match:
            row["city"] = match["city"]
        if match:
            after = match["after"]
            last = max((found.end() for found in _DATE.finditer(after)), default=0)
            count = _PLAIN_NUMBER.search(after, last)
            cut = count.start() if count else len(after)
            row["effective"], row["workers"] = after[:cut].strip(), after[cut:].strip()
            row["month"] = f"{year}-{_MONTH[match['month'][:3].casefold()]:02d}"
        rows.append(row)
    cities = sorted({row.get("city", "") for row in rows} - {""}, key=len, reverse=True)
    for row in joined:
        city = next((c for c in cities if row["company"].endswith(f" {c}")), None)
        if city:
            row["company"], row["city"] = row["company"].removesuffix(city).strip(), city
    return rows


_SC = "https://scworks.org/employer/employer-programs/risk-closing/layoff-notification-reports"
_SC_REST = re.compile(
    r"^(?P<county>.*?) ?(?P<notice>\d+/\d+/\d{2,4}) (?P<effective>.*?) (?P<workers>[\d,]+) "
    r"(?P<action>(?:Permanent|Temporary|Partial)\b[^\d,]*?(?:Layoff|Closure|Closing)\w*)"
    r" ?(?P<address>.*)$",
    re.I,
)


def south_carolina_rows(content: bytes) -> list[Row]:
    rows: list[Row] = []
    for name, rest in two_sides("South Carolina", content, "County", 15, _SC_REST):
        match = _SC_REST.match(rest)
        rows.append({"company": name, **(match.groupdict() if match else {})})
    if not rows or not all(row.get("notice") for row in rows):
        raise _changed("SC", "Some of its rows cannot be told apart")
    return rows


async def _south_carolina(http: HttpGateway, start: date, end: date) -> Listing:
    page = await fetch(http, _SC, large=True)
    anchors = BeautifulSoup(page.text, "html.parser").find_all(
        "a", href=re.compile(r"\.pdf$", re.I)
    )
    files: dict[int, str] = {}
    for anchor in anchors:
        if match := re.match(r"(20\d\d) Layoff Notification", clean(anchor.get_text(" "))):
            files.setdefault(int(match[1]), urljoin(page.url, str(anchor["href"])))
    asked = [year for year in sorted(files, reverse=True) if start.year <= year <= end.year]
    if not asked:
        raise _changed("South Carolina", "The page links to no report for these years")
    pages = []
    for year in asked:
        file = await fetch(http, files[year], large=True)
        pages.append((file.url, south_carolina_rows(file.content)))
    return _listing("SC", pages)


_ID = "https://www.labor.idaho.gov/businesses/layoff-assistance/"
_ID_EDGES = (
    ("notice", 0.0),
    ("updates", 125.0),
    ("company", 180.0),
    ("address", 335.0),
    ("city", 470.0),
    ("site_state", 535.0),
    ("zip", 560.0),
    ("workers", 585.0),
    ("effective", 640.0),
)


def idaho_rows(content: bytes) -> list[Row]:
    rows = pdf_rows("Idaho", content, _ID_EDGES, "Commencing Date", r"^Page \d+")
    for row in rows:
        if row.get("site_state"):
            row["city"] = f"{row.get('city', '')}, {row['site_state']}"
    return rows


async def _idaho(http: HttpGateway, start: date, end: date) -> Listing:
    file = await _linked_file(http, "Idaho", _ID, r"WARN-Notices.*\.pdf")
    return _listing("ID", [(file.url, idaho_rows(file.content))])


# Louisiana and North Dakota post PDF tables, Iowa a workbook, Ohio a CSV file and Connecticut the
# table behind its page of letters.

_LA = "https://www.laworks.net/Downloads/Downloads_WFD.asp"
_LA_FILE = "https://www.laworks.net/Downloads/WFD/WarnNotices{}.pdf"
_LA_REST = re.compile(
    r"^(?P<address>.*?),? (?P<notice>\d+/\d+/\d{2,4}) (?P<effective>.*?\d+/\d+/\d{2,4}) "
    r"(?P<workers>[\d,]+) ?(?P<industry>.*)$"
)


def louisiana_rows(content: bytes) -> list[Row]:
    pieces = [(piece, piece.text.strip()) for piece in pdf_pieces("LA", content)]
    # Every page repeats the headings. The last one stands before its first row.
    heads = {piece.page: n for n, (piece, text) in enumerate(pieces) if text == "Industry"}
    left = next((piece.x for piece, text in pieces if text.startswith("Company Name")), None)
    if not heads or left is None:
        raise _changed("LA", "The PDF has no heading Company Name or Industry")
    cells: list[tuple[str, str]] = []
    name = rest = ""
    for number, (piece, text) in enumerate(pieces):
        if number <= heads.get(piece.page, -1):
            continue
        if piece.x < left + 60:
            if _LA_REST.match(clean(rest)):
                cells.append((name, rest))
                name = rest = ""
            name += f" {text}"
        else:
            rest += f" {text}"
    cells.append((name, rest))
    rows: list[Row] = []
    for company, other in ((clean(name), clean(rest)) for name, rest in cells):
        if not other and (joined := re.match(r"(\D+?) (\d.*)$", company)):
            company, other = joined[1], joined[2]  # A short name and its address in one piece.
        match = _LA_REST.match(other)
        if match is None or len(_DATE.findall(other)) > 3:
            raise _changed("LA", "Some of its rows cannot be told apart")
        rows.append({"company": company, **match.groupdict()})
    return rows


async def _louisiana(http: HttpGateway, start: date, end: date) -> Listing:
    # The file of 2025 runs names and addresses together.
    first = date(2026, 1, 1)
    if end < first:
        raise UpstreamError("Only the notices of Louisiana from 2026 on can be read")
    read = _by_year("LA", _LA_FILE.format, lambda file, _: louisiana_rows(file.content))
    found = await read(http, max(start, first), end)
    if start < first:
        found.note = "The older Louisiana files cannot be read, so its notices start in 2026."
    return found


_ND = (
    "https://www.jobsnd.com/sites/www/files/documents/jsnd-documents/"
    "WARN%20Notices%202015%20to%20present.pdf"
)
_GAP = -1000  # A step of more than one letter's width inside a line leads to the next cell.


def _cells_apart(state: str, content: bytes) -> list[_Piece]:
    """The cells of a PDF whose writer put each row of a table into one string."""
    found: list[_Piece] = []

    def visit(number: int, text: str, cm: list[float], tm: list[float], *_: object) -> None:
        if clean(text):
            found.append(_Piece(number, cm[0] * tm[4] + cm[2] * tm[5] + cm[4], clean(text)))

    try:
        for number, page in enumerate(PdfReader(io.BytesIO(content)).pages):
            stream = page.get_contents()
            if stream is None:
                continue
            steps: list[tuple[Any, bytes]] = []
            for operands, operator in stream.operations:
                if operator != b"TJ":
                    steps.append((operands, operator))
                    continue
                cell = ArrayObject()
                for part in operands[0]:
                    if isinstance(part, int | float) and part < _GAP:
                        # Moving down a line makes the reader hand over the cell by itself.
                        steps += [([cell], b"TJ"), ([NumberObject(0), NumberObject(-30)], b"Td")]
                        cell = ArrayObject()
                    elif isinstance(part, TextStringObject):
                        cell.append(ByteStringObject(part.original_bytes))
                    else:
                        cell.append(part)
                steps.append(([cell], operator))
            stream.operations = steps
            page[NameObject("/Contents")] = stream
            page.extract_text(visitor_text=partial(visit, number))
    except (PyPdfError, ValueError, KeyError, IndexError) as exc:
        raise _changed(state, "The file is not a readable PDF") from exc
    return found


def north_dakota_rows(content: bytes) -> list[Row]:
    pieces = _cells_apart("ND", content)
    notes = next((n for n, piece in enumerate(pieces) if piece.text == "Notes"), None)
    if notes is None:
        raise _changed("ND", "The PDF has no heading Notes")
    # Notes stand in the last column, and so does the number of the page.
    cells = [piece.text for piece in pieces[notes + 1 :] if piece.x < pieces[notes].x - 10]
    rows: list[Row] = []
    names: list[str] = []
    dates = ""
    for cell in cells:
        if cell.startswith("WARN Notices Received"):
            continue
        if not names and rows and cell.startswith("("):
            rows[-1]["workers"] += f" {cell}"
        elif not dates and not day(cell):
            names.append(cell)
        elif day(cell) or not re.search(r"\d", cell):
            dates = f"{dates} {cell}".strip()
        else:
            # The day of the notice comes first, and the days of the layoff follow in many forms.
            notice, *_ = dates.split(" ", 1)
            company = names.pop(0) if names else ""
            while names and company.count("(") > company.count(")"):
                company = f"{company} {names.pop(0)}"
            rows.append(
                {
                    "company": company,
                    "city": " ".join(names),
                    "notice": notice,
                    "effective": dates[len(notice) :].strip(),
                    "workers": cell,
                }
            )
            names, dates = [], ""
    if not rows or names or not all(row["city"] and day(row["notice"]) for row in rows):
        raise _changed("ND", "Some of its rows cannot be told apart")
    return rows


async def _north_dakota(http: HttpGateway, start: date, end: date) -> Listing:
    file = await fetch(http, _ND, large=True)
    return _listing("ND", [(file.url, north_dakota_rows(file.content))])


_IA = "https://workforce.iowa.gov/employers/resources/warn/notices"
_IA_FIRST = "https://workforce.iowa.gov/media/1190/download?inline"
_IA_COLUMNS = {
    "company": "Company",
    "address": "Street Address|Address|Address Line 1",
    "workers": "Number of Employees Affected|Emp #",
    "city": "City",
    "county": "County",
    "action": "Notice Type",
    "notice": "Notice Date",
    "effective": "Layoff Date",
    "industry": "Industry",
}


async def _iowa(http: HttpGateway, start: date, end: date) -> Listing:
    """The state keeps two logs up to date. The event log drops a notice when it is amended.

    The first log keeps those notices, with a sheet for each year since 2022. The event log corrects
    numbers and names. So it counts, and the first log adds only notices that it lacks.
    """
    page = await fetch(http, _IA, large=True)
    anchor = next(
        (
            link
            for link in BeautifulSoup(page.text, "html.parser").find_all("a", href=True)
            if "WARN Event Log" in clean(link.get_text(" "))
        ),
        None,
    )
    if anchor is None:
        raise _changed("IA", "The page links to no event log")
    file = await fetch(http, urljoin(page.url, str(anchor["href"])), large=True)
    rows = sheet_rows("IA", file.content, _IA_COLUMNS)
    pages = [(file.url, rows)]
    note = None
    try:
        first = await fetch(http, _IA_FIRST, large=True)
        added = sheet_rows("IA", first.content, _IA_COLUMNS, r"^20\d\d$")
        listed = Counter(map(_same_event, rows))
        pages.append((first.url, []))
        for row in added:
            if listed[_same_event(row)]:
                listed[_same_event(row)] -= 1
            else:
                pages[1][1].append(row)
    except UpstreamError:
        note_unread()
        note = "Iowa's log of first notices did not open, so notices amended later can be missing."
    for row in (row for _, each in pages for row in each):
        if row["action"].startswith("Amendment"):
            row["action"] = f"Update: {row['action']}"
    return _listing("IA", pages, note)


def _same_event(row: Row) -> tuple[object, ...]:
    """Names and numbers differ between the two logs, so the place and the days tell."""
    amended = row["action"].startswith("Amendment")
    return row["city"].casefold(), day(row["notice"]), day(row["effective"]), amended


_OH = "https://dam.assets.ohio.gov/raw/upload/jfs.ohio.gov/warn/WARN%20{0}/{0}-warn-notice.csv"


def ohio_rows(file: HttpResult) -> list[Row]:
    rows = by_columns(
        "OH",
        [[clean(cell) for cell in line] for line in _csv(file)],
        {
            "company": "Company",
            "received": "Date Received",
            "link": "URL",
            "city": "City/County",
            "action": "Layoff/Closure",
            "workers": "Potential Number Affected",
            "effective": "Layoff Date",
        },
    )
    for row in rows:
        row["city"], _, row["county"] = (part.strip() for part in row["city"].partition("/"))
    return rows


_CT = "https://dolpublicdocumentlibrary.ct.gov/CsblrCategory"
_CT_LETTERS = "/rapid_response/warn_documents"
_CT_FIELDS = {
    "company": "affected_company",
    "notice": "warn_document_date",
    "received": "warn_document_received_date",
    "workers": "number_of_impacted_workers",
    "address": "layoff_locations__",
    "effective": "layoff_dates",
    "closing": "closing_dates_",
}


async def _connecticut(http: HttpGateway, start: date, end: date) -> Listing:
    page_url = f"{_CT}?{urlencode({'prefix': _CT_LETTERS})}"
    pages: list[tuple[str, list[Row]]] = []
    for year in range(end.year, start.year - 1, -1):
        rows: list[Row] = []
        for number in range(_PAGES):
            reply = await fetch(
                http,
                f"{_CT}/GetSpecializedData",
                large=True,
                params={
                    "pageSize": 200,
                    "pageIndex": number,
                    "prefix": _CT_LETTERS,
                    "sortedCol": "warn_document_date",
                    "latestDocumentYear": year,
                    "module": "WARN",
                },
            )
            body: Any = reply.json()
            letters = body.get("blobItems") if isinstance(body, dict) else None
            if not isinstance(letters, list) or not isinstance(body.get("totalPages"), int):
                raise _changed("CT", "Its table has no rows of the known kind")
            for letter in letters:
                facts = letter.get("blobProperties") if isinstance(letter, dict) else None
                if not isinstance(facts, dict) or f"/{year}/" not in str(letter.get("name")):
                    raise _changed("CT", "Its table has no rows of the known kind")
                row = {name: clean(facts.get(key)) for name, key in _CT_FIELDS.items()}
                closing = row.pop("closing")
                row["effective"] = row["effective"] or closing
                row["action"] = f"Closing date {closing}" if day(closing) else ""
                rows.append(row)
            if number + 1 >= body["totalPages"]:
                break
        pages.append((page_url, rows))
    return _listing("CT", pages)


# Codes that a state explains in a legend.
_CODES = {
    "WI": {
        "CL": "Facility closure",
        "WR": "Workforce reduction",
        "AW": "Update: number of affected workers",
        "LS": "Update: layoff schedule",
        "OC": "Update: other change",
        "RN": "Update: notice withdrawn",
    },
    "IN": {
        "CL": "Closure",
        "LO": "Layoff",
        "L/O": "Layoff",
        "LO/CL": "Layoff and closure",
        "LO and CL": "Layoff and closure",
        "CL -Relocating": "Closure (relocating)",
        "PENDING CL": "Pending closure",
        "CL (Holiday)": "Closure (Holiday)",
    },
    "MD": {},
    "DC": {"1": "Layoff", "2": "Permanent closure"},
}


def _coded(state: str, columns: Mapping[str, str]) -> Callable[[HttpResult, int], list[Row]]:
    codes = _CODES[state]

    def parse(page: HttpResult, _: int) -> list[Row]:
        rows = html_rows(state, page, columns)
        for row in rows:
            said = row.get("action", "")
            meant = [codes.get(code, code) for code in said.split(", ")]
            # One update can change two things.
            row["action"] = ", ".join([meant[0], *(m.removeprefix("Update: ") for m in meant[1:])])
            if state == "WI":  # "196 (0)" is the number now and the change since the last notice.
                row["workers"] = re.sub(r" ?\([+-]?[\d,]+\)$", "", row["workers"])
        return rows

    return parse


_NC = (
    "https://www.commerce.nc.gov/data-tools-reports/labor-market-data-tools/workforce-warn-reports/"
    "report-workforce-warn-summary-list-{}"
)
_NC_COLUMNS = {
    "county": "County",
    "number": "Warn Number",
    "notice": "Date of Notice",
    "received": "Date Received by NC",
    "effective": "Effective Date",
    "company": "WARN Notice: WARN Notice Name",
    "action": "WARN notice type",
    "workers": "Number affected at this location",
    "address": "Address 1",
    "city": "City",
}


async def _north_carolina(http: HttpGateway, start: date, end: date) -> Listing:
    """Only the current year is a table. Older years are PDF files."""
    pages: list[tuple[str, list[Row]]] = []
    unread = ""
    years = {end.year, max(start.year, end.year - 1)}
    for year in sorted(years, reverse=True):
        try:
            page = await fetch(http, _NC.format(year), large=True)
            pages.append((page.url, html_rows("North Carolina", page, _NC_COLUMNS)))
        except UpstreamError as exc:
            if exc.upstream_status != 404 and pages:
                note_unread()
                unread = f"The North Carolina list for {year} could not be read just now."
            elif exc.upstream_status != 404 or (year == min(years) and not pages):
                raise
    found = _listing("NC", pages, unread or None)
    first = min((n.notice_date for n in found.notices if n.notice_date), default=None)
    if first and start < first and not unread:
        found.note = (
            f"The North Carolina table starts on {first.isoformat()}. Older years are PDF files, "
            "which are not read."
        )
    return found


async def _virginia(http: HttpGateway, start: date, end: date) -> Listing:
    """The employer's own address stands under its name, and Location is the site."""
    page = await fetch(http, _VA, large=True)
    columns = {
        "company": "Company",
        "notice": "Notice Date",
        "effective": "Impact Date",
        "workers": "Employees Affected",
        "city": "Location",
        "action": "Notice Type",
    }
    rows = html_rows("Virginia", page, columns)
    names = {}
    for cell in BeautifulSoup(page.text, "html.parser").select("table tr td:first-child"):
        name = re.split(r"<br ?/?>", cell.decode_contents(), maxsplit=1)[0]
        names[clean(cell.get_text(" "))] = clean(BeautifulSoup(name, "html.parser").get_text(" "))
    for row in rows:
        row["company"] = names.get(row["company"]) or row["company"]
        row["city"] = re.sub(r", ?VA$", "", row["city"])
    return _listing("VA", [(page.url, rows)])


_VA = "https://virginiaworks.gov/im-an-employer/retain-and-grow/warn-notices/"
_AL = "https://workforce.alabama.gov/warn-list/"
_AK = "https://jobs.alaska.gov/rr/WARN_notices.htm"
_IN = "https://www.in.gov/dwd/warn-notices/current-warn-notices/"
_SD = "https://dlr.sd.gov/workforce_services/businesses/warn_notices.aspx"
_UT = "https://jobs.utah.gov/employer/business/warnnotices.html"
_MD = "https://www.labor.maryland.gov/employment/warn{}.shtml"
_WI = "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices"
_DC = "https://does.dc.gov/page/industry-closings-and-layoffs-warn-notifications-{}"

_ALL = "company, site, workers, notice date and layoff date"
_LINKED = (
    "The number and address come from each notice's own page, which is opened for the first rows."
)


_MD_CITY = re.compile(
    r".*(?:,|\b(?:road|rd|street|avenue|ave|drive|dr|boulevard|blvd|lane|ln|way|parkway|pkwy"
    r"|court|ct|circle|place|plaza|pike|highway|hwy|terrace|run"
    r"|(?:suite|ste|building|unit|room) \S+)\.?) ?"
    r"(?:(?-i:N|S|E|W|NE|NW|SE|SW)\b\.? )?([a-z][a-z' .-]+), ?md\b",
    re.I,
)


def _maryland(columns: Mapping[str, str]) -> Callable[[HttpResult, int], list[Row]]:
    """The city stands in the address, after the last word for a street or a suite."""
    parse = _coded("MD", columns)

    def read(page: HttpResult, year: int) -> list[Row]:
        rows = parse(page, year)
        for row in rows:
            city = _MD_CITY.match(row["address"])
            row["city"] = city[1] if city else ""
        return rows

    return read


async def _indiana(http: HttpGateway, start: date, end: date) -> Listing:
    page = await fetch(http, _IN, large=True)
    columns = {
        "company": "Company",
        "city": "City",
        "workers": "Affected Workers",
        "notice": "Notice Date",
        "effective": "LO/CL Date",
        "industry": "Description of Work/Industry",
        "action": "Notice Type",
    }
    rows = _coded("IN", columns)(page, end.year)
    for row in rows:
        if row["notice"] == "N/A":  # Only the letter tells more, and the name can hold its day.
            row["received"] = row["company"]
    return _listing("IN", [(page.url, rows)])


def _state_list() -> tuple[State, ...]:
    maryland = {
        "notice": "Notice Date",
        "company": "Company",
        "address": "Location",
        "county": "Local Area",
        "workers": "Total Employees",
        "effective": "Effective Date",
        "action": "Type",
    }
    wisconsin = {
        "company": "Company",
        "city": "City",
        "workers": "Affected Workers (Change)",
        "received": "Notice Received",
        "action": "Original Notice Type / Update Type",
        "effective": "Layoff Begin Date",
        "industry": "NAICS Description",
        "county": "County",
    }
    district = {
        "notice": "Notice Date",
        "company": "Organization Name",
        "workers": "Number toEmployees Affected",
        "effective": "Effective Layoff Date",
        "action": "Code Type",
    }
    return (
        State(
            "AL",
            "Alabama",
            _AL,
            _whole_page(
                "AL",
                _AL,
                {
                    "action": "Closing or Layoff",
                    "notice": "Initial Report Date",
                    "effective": "Planned Starting Date",
                    "company": "Company",
                    "city": "City",
                    "workers": "Planned # of Affected Employees",
                },
            ),
            _ALL,
        ),
        State(
            "AK",
            "Alaska",
            _AK,
            _whole_page(
                "AK",
                _AK,
                {
                    "company": "Company",
                    "city": "Location",
                    "notice": "Notice Date",
                    "effective": "Layoff Date",
                    "workers": "Employees Affected",
                },
            ),
            _ALL,
        ),
        *(
            State(
                code,
                name,
                f"https://{_JOBLINK[code]}/search/warn_lookups",
                _joblink(code),
                "company, site, workers and notice date. No layoff date",
                _LINKED,
            )
            for code, name in (
                ("AZ", "Arizona"),
                ("AR", "Arkansas"),
                ("DE", "Delaware"),
                ("KS", "Kansas"),
                ("ME", "Maine"),
                ("VT", "Vermont"),
            )
        ),
        State(
            "CA",
            "California",
            "https://edd.ca.gov/en/jobs_and_training/Layoff_Services_WARN/",
            _california,
            _ALL,
            "The workbook covers the state's current budget year, from July.",
        ),
        State(
            "CT",
            "Connecticut",
            f"{_CT}?{urlencode({'prefix': _CT_LETTERS})}",
            _connecticut,
            _ALL,
            "A notice counts as a closure when the state gives a closing date.",
        ),
        State(
            "DC",
            "District of Columbia",
            _DC.format(_this_year()),
            _by_year("DC", _DC.format, _coded("DC", district)),
            "company, workers, notice date and layoff date. No site address",
        ),
        State(
            "FL",
            "Florida",
            "https://reactwarn.floridajobs.org/WarnList/",
            _florida,
            _ALL,
        ),
        State(
            "GA",
            "Georgia",
            _GA,
            _georgia,
            _ALL,
            "The layoff date and address come from each notice's own page, which is opened for the "
            "first rows.",
        ),
        State("ID", "Idaho", _ID, _idaho, _ALL, "The address can be a head office elsewhere."),
        State(
            "IL",
            "Illinois",
            _IL,
            _illinois,
            _ALL,
            "One file a month, so notices of the current month are missing.",
        ),
        State(
            "IN",
            "Indiana",
            _IN,
            _indiana,
            _ALL,
            "Read from 2008 on. Some revised notices have no date or only the day of revision.",
        ),
        State(
            "IA",
            "Iowa",
            _IA,
            _iowa,
            _ALL,
            "Read from 2022 on, with a few older. An amendment of a notice stands beside it as a "
            "row of its own.",
        ),
        State(
            "LA",
            "Louisiana",
            _LA,
            _louisiana,
            _ALL,
            "A PDF table, read from 2026 on.",
        ),
        State(
            "MD",
            "Maryland",
            _MD.format(""),
            _by_year(
                "MD",
                lambda year: _MD.format("" if year >= _this_year() else year),
                _maryland(maryland),
            ),
            _ALL,
        ),
        State(
            "MI",
            "Michigan",
            "https://www.michigan.gov/leo/bureaus-agencies/wd/data-public-notices/warn-notices",
            _michigan,
            "company, site, workers, layoff date and the day the state posted it",
        ),
        State("MT", "Montana", _MT, _montana, "company, county, workers, notice and layoff date"),
        State(
            "NJ",
            "New Jersey",
            "https://www.nj.gov/labor/business-services/layoffs-and-closing/file-warn-notice/",
            _by_year("NJ", _NJ.format, lambda r, year: new_jersey_rows(r.content, year)),
            "company, city, workers, layoff date and the month of the notice",
            "A PDF table. The state gives the month of a notice and no day.",
        ),
        State(
            "NY",
            "New York",
            "https://dol.ny.gov/warn-dashboard",
            _new_york,
            _ALL,
            "The table behind the state's dashboard, which holds the current year.",
        ),
        State(
            "NC",
            "North Carolina",
            _NC.format(_this_year()),
            _north_carolina,
            _ALL,
        ),
        State(
            "ND",
            "North Dakota",
            _ND,
            _north_dakota,
            _ALL,
            "A PDF table from 2015 on. Few employers file here.",
        ),
        State(
            "OH",
            "Ohio",
            _OH.format(_this_year()),
            _by_year("OH", _OH.format, lambda file, _: ohio_rows(file)),
            "company, city, county, workers, layoff date and the day the state received it",
            "Read from 2026 on. The state posts no such file for older years.",
        ),
        State(
            "OR",
            "Oregon",
            "https://ccwd.hecc.oregon.gov/Layoff/WARN",
            _oregon,
            "company, city, workers and notice date. No layoff date",
        ),
        State(
            "PA",
            "Pennsylvania",
            _PA,
            _pennsylvania,
            "company, site, workers, layoff date and the month of the notice",
            "The state gives the month of a notice and no day.",
        ),
        State("RI", "Rhode Island", _RI, _rhode_island, _ALL, "Read from 2024 on."),
        State("SC", "South Carolina", _SC, _south_carolina, _ALL, "A PDF table."),
        State(
            "SD",
            "South Dakota",
            _SD,
            _whole_page(
                "SD",
                _SD,
                {
                    "company": "Company",
                    "city": "Location",
                    "received": "Date Received",
                    "workers": "Employees Affected",
                },
            ),
            "company, city, workers and notice date. No layoff date",
        ),
        State(
            "TX",
            "Texas",
            "https://www.twc.texas.gov/data-reports/warn-notice",
            _texas,
            _ALL,
            "Read from 2019 on.",
        ),
        State(
            "UT",
            "Utah",
            _UT,
            _whole_page(
                "UT",
                _UT,
                {
                    "notice": "Date of Notice",
                    "company": "Company Name",
                    "city": "Location",
                    "workers": "Affected Workers",
                },
            ),
            "company, city, workers and notice date. No layoff date",
        ),
        State("VA", "Virginia", _VA, _virginia, _ALL),
        State("WA", "Washington", _WA, _washington, _ALL),
        State(
            "WI",
            "Wisconsin",
            _WI,
            _by_year(
                "WI",
                lambda year: _WI if year >= _this_year() else f"{_WI}/{year}",
                _coded("WI", wisconsin),
            ),
            _ALL,
            "Updates of a notice stand beside it as rows of their own.",
        ),
    )


STATES = {state.code: state for state in _state_list()}

# Lists that could not be read in December 2026, and why.
NOT_READ = {
    "CO": ("Colorado", "The state's site refuses automated readers."),
    "HI": ("Hawaii", "The state's list did not open."),
    "KY": ("Kentucky", "The state's site refuses automated readers."),
    "MA": ("Massachusetts", "The state's site refuses automated readers."),
    "MN": ("Minnesota", "The state's site asks for a bot check."),
    "MS": ("Mississippi", "The state posts quarterly PDF files, and no list page opened."),
    "MO": ("Missouri", "The state's site asks for a bot check."),
    "NE": ("Nebraska", "The state's report page returns no events."),
    "NH": ("New Hampshire", "The state's site refuses automated readers."),
    "NM": ("New Mexico", "The state's site refuses automated readers."),
    "NV": ("Nevada", "The state's site refuses automated readers."),
    "OK": ("Oklahoma", "The state's site closed the connection."),
    "TN": ("Tennessee", "The state's site refuses automated readers."),
    "WV": ("West Virginia", "The state posts the letters as PDF files and no table."),
    "WY": ("Wyoming", "The state's site refuses automated readers."),
}
