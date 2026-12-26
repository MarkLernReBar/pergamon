"""Students who learn English, by school district, from the newest files that name them.

The Common Core of Data has not published them for a district since 2021-22. The Civil Rights Data
Collection of the US Department of Education counts them in every public school every two years, so
the schools of a district add up to a newer number. Four states post a yearly file of their own that
is newer still and that carries the state's district code, which the federal list also has.
"""

from __future__ import annotations

import asyncio
import csv
import html
import io
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from urllib.parse import urljoin

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.bulk_files import Memory, free_memory, read_file, read_zip_members
from pergamon.providers.workbook_rows import sheet_rows

FEDERAL_HOST = "civilrightsdata.ed.gov"
CALIFORNIA_HOST = "www3.cde.ca.gov"
ILLINOIS_HOST = "www.isbe.net"
NEW_YORK_HOST = "www.p12.nysed.gov"
TEXAS_HOST = "rptsvr1.tea.texas.gov"
_FEDERAL_FIRST = 2023
_CALIFORNIA_FIRST = 2025
_ILLINOIS_PAGE = f"https://{ILLINOIS_HOST}/pages/illinois-state-report-card-data.aspx"
_ILLINOIS_FILE = re.compile(
    r"SourceUrl=(/Documents/(20)?(\d\d)-(?:Report-Card|RC)-Pub(?:lic)?-Data-Set\.xlsx)", re.I
)
_NEW_YORK_PAGE = f"https://{NEW_YORK_HOST}/irs/statistics/enroll-n-staff/home.html"
_NEW_YORK_FILE = re.compile(
    r'href="([^"]*enrollment-public-district-(20\d\d)-(\d\d)-english-language-learners\.xlsx[^"]*)"',
    re.I,
)
_NEW_YORK_HEADS = (
    "School_Year",
    "State_District_Identifier",
    "Subgroup_Name",
    "PreK-12 Total",
)
_TEXAS_PAGE = f"https://{TEXAS_HOST}/adhocrpt/adspr.html"
_TEXAS_YEAR = re.compile(r'<option[^>]*value="(\d\d)"[^>]*>\s*(20\d\d)-20\d\d\s*<', re.I)
_TEXAS_HEADS = ("YEAR", "DISTRICT NUMBER", "ALL ENROLLMENT", "EMERGENT BILINGUAL")
_MAX_UNPACKED = 200_000_000
_MAX_TEXT = 90_000_000
_SECONDS = 90.0
_FEDERAL_COLUMNS = (
    "LEAID",
    "SCH_ENR_EL_M",
    "SCH_ENR_EL_F",
    "SCH_ENR_EL_X",
    "TOT_ENR_M",
    "TOT_ENR_F",
    "TOT_ENR_X",
)
_NAME = "The file of English learners"


@dataclass(frozen=True, slots=True)
class Learners:
    """What one file says about one district."""

    learners: int | None
    students: int | None
    # Schools that gave no number. Only the federal file is by school.
    silent_schools: int = 0
    without_charters: int | None = None


@dataclass(frozen=True, slots=True)
class LearnerFile:
    year: int  # The year in which the school year starts.
    url: str
    source: str
    note: str
    # By federal district ID, or by the state's own code for a state file.
    districts: Mapping[str, Learners]


def _count(text: str) -> int | None:
    """A count. Codes below zero, stars and blanks mean that there is none."""
    digits = text.strip().replace(",", "").removesuffix(".0")
    return int(digits) if digits.isdigit() else None


def read_federal(content: bytes) -> dict[str, Learners]:
    """Add up the schools of each district."""
    reader = csv.reader(io.TextIOWrapper(io.BytesIO(content), "latin-1", newline=""))
    head = next(reader, [])
    if missing := [name for name in _FEDERAL_COLUMNS if name not in head]:
        raise UpstreamError(f"{_NAME} of the Department of Education lacks {missing}")
    key, *places = (head.index(name) for name in _FEDERAL_COLUMNS)
    learners: dict[str, int] = {}
    students: dict[str, int] = {}
    silent: dict[str, int] = {}
    for cells in reader:
        if len(cells) != len(head):
            raise UpstreamError(f"{_NAME} of the Department of Education is damaged")
        district = cells[key].zfill(7)
        counts = [_count(cells[place]) for place in places]
        own = [n for n in counts[:3] if n is not None]
        if own:
            learners[district] = learners.get(district, 0) + sum(own)
            total = sum(n for n in counts[3:] if n is not None)
            students[district] = students.get(district, 0) + total
        else:
            silent[district] = silent.get(district, 0) + 1
    if not learners:
        raise UpstreamError(f"{_NAME} of the Department of Education has no counts")
    return {
        district: Learners(learners.get(district), students.get(district), silent.get(district, 0))
        for district in {*learners, *silent}
    }


def read_california(content: bytes) -> tuple[int, dict[str, Learners]]:
    """The year and the districts of the Census Day file."""
    reader = csv.DictReader(
        io.TextIOWrapper(io.BytesIO(content), "cp1252", errors="replace", newline=""),
        delimiter="\t",
    )
    names = {(name or "").removeprefix("ï»¿") for name in reader.fieldnames or ()}
    needed = {
        "AcademicYear",
        "AggregateLevel",
        "CountyCode",
        "DistrictCode",
        "Charter",
        "ReportingCategory",
        "TOTAL_ENR",
    }
    if missing := sorted(needed - names):
        raise UpstreamError(f"{_NAME} of California lacks {missing}")
    held: dict[str, dict[tuple[str, str], int | None]] = {}
    year = 0
    for row in reader:
        if row["AggregateLevel"] != "D" or row["ReportingCategory"] not in ("ELAS_EL", "TA"):
            continue
        year = year or int(row.get("AcademicYear", "0")[:4])
        code = f"CA-{row['CountyCode'].zfill(2)}{row['DistrictCode'].zfill(5)}"
        held.setdefault(code, {})[row["ReportingCategory"], row["Charter"]] = _count(
            row["TOTAL_ENR"] or ""
        )
    out = {
        code: Learners(
            values.get(("ELAS_EL", "ALL")),
            values.get(("TA", "ALL")),
            without_charters=values.get(("ELAS_EL", "N")),
        )
        for code, values in held.items()
    }
    if not year or not any(one.learners is not None for one in out.values()):
        raise UpstreamError(f"{_NAME} of California has no counts by district")
    return year, out


_ROW = b"<row "
_CELL = re.compile(rb'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', re.S)
_VALUE = re.compile(rb"<(?:v|t)[^>]*>(.*?)</(?:v|t)>", re.S)
_ILLINOIS_HEADS = (
    "RCDTS",
    "Level",
    "# Student Enrollment",
    "# Student Enrollment - EL",
)


def read_illinois(sheet: bytes, strings: bytes) -> dict[str, Learners]:
    """Three of 900 columns. A general Excel reader takes a minute for this sheet."""
    texts = [
        html.unescape(re.sub(r"<[^>]+>", "", one))
        for one in re.findall(r"<si>(.*?)</si>", strings.decode("utf-8", "replace"), re.S)
    ]

    def value(attributes: bytes, body: bytes) -> str:
        found = _VALUE.search(body or b"")
        if found is None:
            return ""
        text = html.unescape(found[1].decode("utf-8", "replace"))
        if b't="s"' in attributes:
            return texts[int(text)] if int(text) < len(texts) else ""
        return text

    head, *rows = sheet.split(_ROW)[1:] or [b""]
    columns = {value(attributes, body): name for name, attributes, body in _CELL.findall(head)}
    if missing := [name for name in _ILLINOIS_HEADS if name not in columns]:
        raise UpstreamError(f"{_NAME} of Illinois lacks {missing}")
    places = [
        re.compile(rb'<c r="' + columns[name] + rb'\d+"([^>]*?)(?:/>|>(.*?)</c>)', re.S)
        for name in _ILLINOIS_HEADS
    ]
    out = {}
    for row in rows:
        code, kind, students, learners = (
            value(found[1], found[2]) if (found := place.search(row)) else "" for place in places
        )
        if kind == "District":
            # The last four digits number the school, and they are zero for a district.
            out[f"IL-{code[:14]}"] = Learners(_count(learners), _count(students))
    if not any(one.learners is not None for one in out.values()):
        raise UpstreamError(f"{_NAME} of Illinois has no counts by district")
    return out


def read_new_york(content: bytes, span: str) -> dict[str, Learners]:
    """The two rows of each district, learners and everyone else, make up its enrollment."""
    title = f"{_NAME} of New York"
    held: dict[str, dict[str, int | None]] = {}
    for row in sheet_rows(content, _NEW_YORK_HEADS, title=title, sheet=f"public-district-{span}"):
        if row["School_Year"] == span:
            code = f"NY-{row['State_District_Identifier'].zfill(12)}"
            held.setdefault(code, {})[row["Subgroup_Name"]] = _count(row["PreK-12 Total"])
    out = {}
    for code, counts in held.items():
        learners = counts.get("English Language Learner")
        others = counts.get("Not English Language Learner")
        both = learners is not None and others is not None
        out[code] = Learners(learners, (learners or 0) + (others or 0) if both else None)
    if not any(one.learners is not None for one in out.values()):
        raise UpstreamError(f"{title} has no counts by district")
    return out


def read_texas(content: bytes, span: str) -> dict[str, Learners]:
    """Texas calls them emergent bilingual students."""
    lines = content.decode("utf-8-sig", "replace").splitlines()
    first = next((n for n, line in enumerate(lines) if "DISTRICT NUMBER" in line), None)
    if first is None:
        raise UpstreamError(f"{_NAME} of Texas did not come from the report server")
    reader = csv.DictReader(lines[first:])
    if missing := [name for name in _TEXAS_HEADS if name not in (reader.fieldnames or ())]:
        raise UpstreamError(f"{_NAME} of Texas lacks {missing}")
    out = {
        f"TX-{(row['DISTRICT NUMBER'] or '').zfill(6)}": Learners(
            _count(row["EMERGENT BILINGUAL"] or ""), _count(row["ALL ENROLLMENT"] or "")
        )
        for row in reader
        if row["YEAR"] == span
    }
    if not any(one.learners is not None for one in out.values()):
        raise UpstreamError(f"{_NAME} of Texas has no counts by district")
    return out


class LearnerFiles:
    """The newest file of each publisher, kept for a day."""

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()

    STATES = ("CA", "IL", "NY", "TX")

    async def federal(self) -> LearnerFile:
        return await self._memory.remember("federal", lambda: self._freed(self._federal))

    async def state(self, code: str) -> LearnerFile:
        build = {
            "CA": self._california,
            "IL": self._illinois,
            "NY": self._new_york,
            "TX": self._texas,
        }[code]
        return await self._memory.remember(code, lambda: self._freed(build))

    @staticmethod
    async def _freed(build: Callable[[], Awaitable[LearnerFile]]) -> LearnerFile:
        try:
            return await build()
        finally:
            free_memory()

    async def _is_zip(self, url: str) -> bool:
        """The site answers with its front page, and no error, to an address without a file."""
        result = await self._http.get(
            url,
            allowed_hosts=(FEDERAL_HOST,),
            headers={"Range": "bytes=0-3", "Accept-Encoding": "identity"},
            timeout_seconds=_SECONDS,
        )
        if result.status_code == 404:
            return False
        ensure_success(result, provider=FEDERAL_HOST)
        return result.content[:4] == b"PK\x03\x04"

    async def _federal(self) -> LearnerFile:
        for year in range(_today().year - 1, _FEDERAL_FIRST - 1, -1):
            span = f"{year}-{(year + 1) % 100:02}"
            url = f"https://{FEDERAL_HOST}/assets/ocr/docs/{span}-crdc-data.zip"
            if not await self._is_zip(url):
                continue
            files = await read_zip_members(
                self._http,
                self._settings,
                provider=FEDERAL_HOST,
                url=url,
                allowed_hosts=(FEDERAL_HOST,),
                wanted=lambda name: name.endswith("SCH/Enrollment.csv"),
                max_bytes=_MAX_UNPACKED,
                timeout_seconds=_SECONDS,
            )
            if len(files) != 1:
                raise UpstreamError(f"{url} has no file of enrollment by school")
            districts = await asyncio.to_thread(read_federal, *files.values())
            return LearnerFile(
                year,
                url,
                "US Department of Education Civil Rights Data Collection",
                "added up from the schools of each district",
                districts,
            )
        raise UpstreamError("The Civil Rights Data Collection has no file at its usual address")

    async def _california(self) -> LearnerFile:
        for year in range(_today().year, _CALIFORNIA_FIRST - 1, -1):
            span = f"{year % 100:02}{(year + 1) % 100:02}"
            # A corrected file has -v2 at the end.
            for ending in ("-v2", ""):
                url = f"https://{CALIFORNIA_HOST}/demo-downloads/census/cdenroll{span}{ending}.txt"
                try:
                    found = await read_file(
                        self._http,
                        self._settings,
                        provider=CALIFORNIA_HOST,
                        url=url,
                        allowed_hosts=(CALIFORNIA_HOST,),
                        max_bytes=_MAX_TEXT,
                        whole=True,  # The server ignores a request for a part.
                        timeout_seconds=_SECONDS,
                    )
                except UpstreamError as exc:
                    if exc.upstream_status == 404:
                        continue
                    raise
                starts, districts = await asyncio.to_thread(read_california, found.content)
                return LearnerFile(
                    starts,
                    url,
                    "California Department of Education, Census Day Enrollment",
                    "counted on one day in October, with the charter schools in the district",
                    districts,
                )
        raise UpstreamError("California has no Census Day file at its usual address")

    async def _illinois(self) -> LearnerFile:
        page = await self._http.get(
            _ILLINOIS_PAGE, allowed_hosts=(ILLINOIS_HOST,), timeout_seconds=_SECONDS
        )
        ensure_success(page, provider=ILLINOIS_HOST)
        listed = {
            2000 + int(short): path
            for path, _, short in _ILLINOIS_FILE.findall(html.unescape(page.text))
        }
        if not listed:
            raise UpstreamError("Illinois no longer lists its report card files")
        year = max(listed)
        url = f"https://{ILLINOIS_HOST}/_layouts/15/Download.aspx?SourceUrl={listed[year]}"
        files = await read_zip_members(
            self._http,
            self._settings,
            provider=ILLINOIS_HOST,
            url=url,
            allowed_hosts=(ILLINOIS_HOST,),
            wanted=lambda name: name in ("xl/worksheets/sheet2.xml", "xl/sharedStrings.xml"),
            max_bytes=_MAX_UNPACKED,
            timeout_seconds=_SECONDS,
        )
        if len(files) != 2:
            raise UpstreamError(f"{url} is not the usual workbook")
        districts = await asyncio.to_thread(
            read_illinois, files["xl/worksheets/sheet2.xml"], files["xl/sharedStrings.xml"]
        )
        return LearnerFile(
            year - 1,
            url,
            "Illinois State Board of Education, Report Card Public Data Set",
            "counts under 10 are hidden",
            districts,
        )

    async def _page(self, url: str, host: str) -> str:
        page = await self._http.get(url, allowed_hosts=(host,), timeout_seconds=_SECONDS)
        ensure_success(page, provider=host)
        return page.text

    async def _new_york(self) -> LearnerFile:
        found = _NEW_YORK_FILE.findall(await self._page(_NEW_YORK_PAGE, NEW_YORK_HOST))
        if not found:
            raise UpstreamError("New York no longer lists its file of English learners")
        link, starts, ends = max(found, key=lambda one: one[1])
        url = urljoin(_NEW_YORK_PAGE, html.unescape(link))
        file = await self._http.get(url, allowed_hosts=(NEW_YORK_HOST,), timeout_seconds=_SECONDS)
        ensure_success(file, provider=NEW_YORK_HOST)
        return LearnerFile(
            int(starts),
            url,
            "New York State Education Department, public school enrollment",
            "counted on one day in October, without charter schools, and small counts are hidden",
            await asyncio.to_thread(read_new_york, file.content, f"{starts}-{ends}"),
        )

    async def _texas(self) -> LearnerFile:
        years = dict(_TEXAS_YEAR.findall(await self._page(_TEXAS_PAGE, TEXAS_HOST)))
        if not years:
            raise UpstreamError("Texas no longer lists the years of its report on programs")
        code = max(years, key=lambda one: years[one])
        starts = int(years[code])
        url = (
            f"https://{TEXAS_HOST}/cgi/sas/broker?_service=marykay&_program=adhoc.std_driver1.sas"
            f"&RptClass=StudPgm&_debug=0&SchoolYr={code}&report=StateDistrict&format=csv"
        )
        file = await self._http.get(url, allowed_hosts=(TEXAS_HOST,), timeout_seconds=_SECONDS)
        ensure_success(file, provider=TEXAS_HOST)
        return LearnerFile(
            starts,
            url,
            "Texas Education Agency, Student Program and Special Populations Reports",
            "counted in the fall as emergent bilingual students, and small counts are hidden",
            await asyncio.to_thread(read_texas, file.content, f"{starts}-{starts + 1}"),
        )


def _today() -> date:
    return datetime.now(UTC).date()
