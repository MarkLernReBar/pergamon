"""US community health centers (FQHCs) with their sites, yearly report and federal grants.

The Health Resources and Services Administration (HRSA) posts whole files and no search.

- The site file lists every active place of care, with the organization that runs it. New each day.
- The yearly Uniform Data System report has one row for each organization: patients, patients with
  limited English, staff, money and the electronic health record system. New once a year.
- The grant files list active HRSA grants and the money for each award year. New each day.
"""

from __future__ import annotations

import asyncio
import csv
import io
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal, TypeVar

from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Award, Organization, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file
from pergamon.providers.cms_owners import _Name, _Term, _terms
from pergamon.providers.health_records import record_system, resolve_system
from pergamon.providers.state_option import State
from pergamon.providers.utils import site_fields

_HOST = "data.hrsa.gov"
_FILES = f"https://{_HOST}/DataDownload"
_SITES = f"{_FILES}/DD_Files/Health_Center_Service_Delivery_and_LookAlike_Sites.csv"
_ACTIVE = f"{_FILES}/DD_Files/EHB_ACTIVE_GRANT_FA_AGR.csv"
_AMOUNTS = f"{_FILES}/DD_Files/FS_EHB_AWARD_GRANT_FA_AGR_MVX.csv"
_REPORT = f"{_FILES}/StaticDocuments/{{kind}}-{{year}}.xlsx"
_ABOUT = "https://data.hrsa.gov/data/download"
_ABOUT_REPORT = "https://data.hrsa.gov/tools/data-reporting/program-data"
_MAX_BYTES = 150_000_000
_MIN_ROWS = 100
_MIN_ALIKES = 10
_KINDS: dict[str, str] = {"H80": "awardee", "LAL": "look_alike"}

Json = dict[str, JsonValue]
T = TypeVar("T")
Row = dict[str, str]

# Sheet, column and name of each number in the yearly report.
_NUMBERS: tuple[tuple[str, str, str], ...] = (
    ("Table4", "T4_L6_Ca", "patients"),
    ("Table3B", "T3b_L12_Ca", "limited_english_patients"),
    ("Table5", "T5_L8_Ca", "physicians_fte"),
    ("Table5", "T5_L10a_Ca", "nurse_practitioners_and_assistants_fte"),
    ("Table5", "T5_L16_Ca", "dentists_fte"),
    ("Table5", "T5_L27b_Ca", "interpreters_fte"),
    ("Table5", "T5_L34_Ca", "staff_fte"),
    ("Table9D", "T9d_L14_Cb", "patient_revenue"),
    ("Table9E", "T9e_L1g_Ca", "health_center_grants"),
    ("Table9E", "T9e_L11_Ca", "other_revenue"),
)
_RECORDS: tuple[tuple[str, str], ...] = (
    ("Tehr_L1a1_Ca", "vendor"),
    ("Tehr_L1a7_Ca", "other_vendor"),
    ("Tehr_L1a2_Ca", "product"),
    ("Tehr_L1a3_Ca", "version"),
    ("Tehr_L1b_Ca", "switched"),
    ("Tehr_L1c_Ca", "several"),
)
_INFO = {
    "name": "HealthCenterName",
    "street": "HealthCenterStreetAddress",
    "city": "HealthCenterCity",
    "state": "HealthCenterState",
    "zip": "HealthCenterZIPCode",
    "director": "ProjectDirector",
    "phone": "ProjectDirectorPhone",
    "email": "ProjectDirectorEmail",
    "area": "UrbanRuralFlag",
}
_SITE_COLUMNS = {
    "grant": "Health Center Number",
    "org_id": "BHCMIS Organization Identification Number",
    "site": "Site Name",
    "street": "Site Address",
    "city": "Site City",
    "state": "Site State Abbreviation",
    "zip": "Site Postal Code",
    "phone": "Site Telephone Number",
    "website": "Site Web Address",
    "hours": "Operating Hours per Week",
    "setting": "Health Center Service Delivery Site Location Setting Description",
    "status": "Site Status Description",
    "npi": "FQHC Site NPI Number",
    "location": "Health Center Location Type Description",
    "kind": "Health Center Type Description",
    "added": "Site Added to Scope this Date",
    "org": "Health Center Name",
    "org_street": "Health Center Organization Street Address",
    "org_city": "Health Center Organization City",
    "org_state": "Health Center Organization State",
    "org_zip": "Health Center Organization ZIP Code",
    "county": "Complete County Name",
    "file_day": "Data Warehouse Record Create Date",
}
_GRANT_COLUMNS = {
    "year": "Award Year",
    "grantee": "Grantee Name",
    "street": "Grantee Address",
    "city": "Grantee City",
    "state": "Grantee State Abbreviation",
    "zip": "Grantee ZIP Code",
    "code": "Grant Activity Code",
    "grant": "Grant Number",
    "start": "Project Period Start Date",
    "end": "Grant Project Period End Date",
    "area": "HRSA Program Area Name",
    "program": "Grant Program Name",
    "purpose": "Uniform Data System Grant Program Description",
    "county": "Complete County Name",
    "file_day": "Data Warehouse Record Create Date",
    "abstract": "Abstract",
    "uei": "Unique Entity Identifier",
}
_AMOUNT_COLUMNS = {
    "year": "Award Year", "amount": "Financial Assistance", "grant": "Grant Number",
    "file_day": "Data Warehouse Record Create Date",
}  # fmt: skip


def _us_day(text: str) -> str | None:
    try:
        return datetime.strptime(text.strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return None


def _read_csv(content: bytes, columns: dict[str, str], what: str) -> Iterable[list[str]]:
    """The asked columns of each row, in the asked order."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UpstreamError(f"The HRSA {what} is not readable text") from exc
    reader = csv.reader(io.StringIO(text))
    head = next(reader, [])
    if missing := [name for name in columns.values() if name not in head]:
        raise UpstreamError(f"The HRSA {what} has no column {missing[0]}")
    places = [head.index(name) for name in columns.values()]
    last = max(places)
    try:
        for row in reader:
            if len(row) > last:
                yield [" ".join(row[n].split()) for n in places]
            elif any(cell.strip() for cell in row):
                raise UpstreamError(f"The HRSA {what} has a row that is cut short")
    except csv.Error as exc:
        raise UpstreamError(f"The HRSA {what} is not a readable CSV file") from exc


def _sites(content: bytes) -> list[Row]:
    rows = [
        dict(zip(_SITE_COLUMNS, row, strict=True))
        for row in _read_csv(content, _SITE_COLUMNS, "site file")
    ]
    if len(rows) < _MIN_ROWS:
        raise UpstreamError(f"The HRSA site file has only {len(rows)} rows")
    return [row for row in rows if row["status"] == "Active"]


# The yearly report


@dataclass(slots=True)
class _Report:
    """What one organization reported for one year."""

    kind: str
    year: int
    info: Row
    numbers: dict[str, float] = field(default_factory=dict)
    hidden: set[str] = field(default_factory=set)
    records: Row = field(default_factory=dict)

    @property
    def systems(self) -> list[str]:
        names = [self.records.get("vendor", ""), self.records.get("other_vendor", "")]
        named = [name for name in names if name and not name.lower().startswith("other")]
        return list(dict.fromkeys(record_system(name) for name in named))

    @property
    def share(self) -> float | None:
        some, every = (self.numbers.get(k) for k in ("limited_english_patients", "patients"))
        return round(100 * some / every, 1) if some is not None and every else None


def _cells(sheet: Any, columns: Sequence[str], *, labels: bool) -> dict[str, list[str]]:
    rows = sheet.iter_rows(values_only=True)
    head = [str(cell) for cell in next(rows, ())]
    wanted = ("GrantNumber", *columns)
    if missing := [name for name in wanted if name not in head]:
        raise UpstreamError(f"The HRSA yearly report has no column {missing[0]}")
    places = [head.index(name) for name in wanted]
    if labels:
        next(rows, None)
    out = {}
    for row in rows:
        cells = ["" if row[n] is None else " ".join(str(row[n]).split()) for n in places]
        if cells[0] and cells[0] != "-":
            out[cells[0]] = cells[1:]
    return out


def _reports(content: bytes, kind: str, year: int) -> dict[str, _Report]:
    try:
        book = load_workbook(io.BytesIO(content), read_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise UpstreamError("The HRSA yearly report is not a readable workbook") from exc
    try:
        need = {"HealthCenterInfo", "HITInformation", *(sheet for sheet, _, _ in _NUMBERS)}
        if missing := sorted(need - set(book.sheetnames)):
            raise UpstreamError(f"The HRSA yearly report has no sheet {missing[0]}")
        info = _cells(book["HealthCenterInfo"], ("BHCMISID", "ReportingYear", *_INFO.values()),
                      labels=False)  # fmt: skip
        out = {}
        for grant, (org_id, said, *cells) in info.items():
            if said != str(year):
                raise UpstreamError(f"The HRSA report for {year} holds the year {said}")
            row = {k: v for k, v in zip(_INFO, cells, strict=True) if v and v != "-"}
            out[grant] = _Report(_KINDS[kind], year, row | {"org_id": org_id})
        for sheet in dict.fromkeys(sheet for sheet, _, _ in _NUMBERS):
            some = [(column, name) for one, column, name in _NUMBERS if one == sheet]
            for grant, cells in _cells(
                book[sheet], [column for column, _ in some], labels=True
            ).items():
                report = out.get(grant)
                for (_, name), cell in zip(some, cells, strict=True):
                    if report is None or cell in ("", "-"):
                        continue
                    if set(cell) == {"-"}:
                        report.hidden.add(name)
                        continue
                    try:
                        report.numbers[name] = float(cell)
                    except ValueError:
                        raise UpstreamError(
                            f"The HRSA yearly report has {cell[:40]!r} in place of a number"
                        ) from None
        for grant, cells in _cells(
            book["HITInformation"], [column for column, _ in _RECORDS], labels=True
        ).items():
            if report := out.get(grant):
                named = zip((name for _, name in _RECORDS), cells, strict=True)
                report.records = {k: v for k, v in named if v.strip("- ")}
    finally:
        book.close()
    if len(out) < (_MIN_ROWS if kind == "H80" else _MIN_ALIKES):
        raise UpstreamError(f"The HRSA yearly report has only {len(out)} organizations")
    return out


# Grants


def _grants(content: bytes) -> list[Row]:
    """One row for each grant, with its last award year."""
    kept: dict[str, Row] = {}
    for cells in _read_csv(content, _GRANT_COLUMNS, "grant file"):
        row = dict(zip(_GRANT_COLUMNS, cells, strict=True))
        if (old := kept.get(row["grant"])) is None or row["year"] >= old["year"]:
            kept[row["grant"]] = row
    if len(kept) < _MIN_ROWS:
        raise UpstreamError(f"The HRSA grant file has only {len(kept)} grants")
    return list(kept.values())


def _amounts(content: bytes) -> dict[str, dict[int, float]]:
    out: dict[str, dict[int, float]] = defaultdict(dict)
    for year, amount, grant, _ in _read_csv(content, _AMOUNT_COLUMNS, "award file"):
        try:
            when, dollars = int(year), float(amount or 0)
        except ValueError:
            raise UpstreamError("The HRSA award file has an amount that is not a number") from None
        out[grant][when] = out[grant].get(when, 0.0) + dollars
    if len(out) < _MIN_ROWS:
        raise UpstreamError(f"The HRSA award file has only {len(out)} grants")
    return dict(out)


# Options

_LIMIT = Field(default=20, ge=1, le=100, description="Rows to return.")
_OFFSET = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")
_CITY = Field(default=None, min_length=2, max_length=60, description="City name.")
_ORG_ID = Field(
    default=None,
    min_length=3,
    max_length=12,
    description="organization_id from organizations.search. HRSA calls it the BHCMIS ID.",
)


class OrganizationSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None, min_length=2, max_length=120, description="Words in the organization name."
    )
    state: State | None = None
    city: str | None = _CITY
    kind: Literal["awardee", "look_alike"] | None = Field(
        default=None,
        description=(
            "awardee gets a federal health center grant. look_alike meets the same rules without "
            "the grant."
        ),
    )
    record_system: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Electronic health record system, such as Epic, eClinicalWorks or NextGen.",
    )
    switched_record_system: bool = Field(
        default=False,
        description="Only organizations that changed their system in the report year.",
    )
    min_patients: int | None = Field(default=None, ge=0, le=10_000_000)
    max_patients: int | None = Field(default=None, ge=0, le=10_000_000)
    min_limited_english_percent: float | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Lowest share of patients with limited English, in percent.",
    )
    sort: Literal["patients", "limited_english_patients", "limited_english_percent", "name"] = (
        Field(default="patients", description="Largest first, or by name.")
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> OrganizationSearch:
        low, high = self.min_patients, self.max_patients
        if low is not None and high is not None and low > high:
            raise ValueError("min_patients is more than max_patients")
        return self


class SiteSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the site or organization name.",
    )
    organization_id: str | None = _ORG_ID
    state: State | None = None
    city: str | None = _CITY
    county: str | None = Field(
        default=None, min_length=2, max_length=60, description="County name, such as Wayne County."
    )
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$", description="5-digit ZIP code.")
    added_since: date | None = Field(
        default=None, description="Only sites that HRSA approved on or after this date."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> SiteSearch:
        if not any(
            (self.query, self.organization_id, self.state, self.city, self.county, self.zip_code,
             self.added_since)
        ):  # fmt: skip
            raise ValueError("Give a query, organization_id, place or added_since")
        return self


class GrantSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    recipient: str | None = Field(
        default=None, min_length=2, max_length=120, description="Words in the recipient name."
    )
    program: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the program name, or its activity code. H80 is the Health Center Program."
        ),
    )
    grant_number: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9]{8,14}$", description="Such as H80CS00142."
    )
    uei: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9]{12}$", description="Unique Entity ID of the recipient."
    )
    state: State | None = None
    city: str | None = _CITY
    ends_from: date | None = Field(
        default=None, description="Only grants that end on or after this date."
    )
    ends_to: date | None = Field(
        default=None, description="Only grants that end on or before this date."
    )
    sort: Literal["amount", "end_date"] = Field(
        default="amount", description="Largest latest award first, or soonest end first."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> GrantSearch:
        if not any(
            (self.recipient, self.program, self.grant_number, self.uei, self.state, self.city,
             self.ends_to)
        ):  # fmt: skip
            raise ValueError("Give a recipient, program, grant_number, uei, place or ends_to")
        if self.ends_from and self.ends_to and self.ends_from > self.ends_to:
            raise ValueError("ends_from is after ends_to")
        return self


@dataclass(slots=True)
class _Organization:
    """One organization over both files. A few hold two grants."""

    org_id: str
    sites: list[Row]
    grants: list[str]
    report: _Report | None


def _fits(terms: Sequence[_Term], *names: str) -> bool:
    return not terms or all(term.starts(_Name.of(*names)) for term in terms)


def _same(asked: str | None, value: str) -> bool:
    return asked is None or " ".join(asked.upper().split()) == value.upper()


def _county(asked: str | None, value: str) -> bool:
    def bare(text: str) -> str:
        words = text.upper().replace(".", "").split()
        return " ".join(w for w in words if w not in {"COUNTY", "PARISH", "BOROUGH"})

    return asked is None or bare(asked) == bare(value)


class HealthCentersAdapter(SourceAdapter):
    provider_id = "hrsa-health-centers"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._daily = Memory(21_600)
        self._yearly = Memory(86_400)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US community health centers (HRSA)",
            description=(
                "Every federally qualified health center (FQHC), community health center and "
                "look-alike in the US, one row for each organization, with its clinics, patients, "
                "patients with limited English, doctors, interpreters, electronic health record "
                "system and HRSA grants."
            ),
            homepage=_ABOUT,
            license="US government work",
            attribution="Health Resources and Services Administration (HRSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.search",
                    summary=(
                        "Which federally qualified health centers and community health centers are "
                        "in this state, how many clinics, patients, doctors and interpreters do "
                        "they have, and which health record system do they use?"
                    ),
                    input_model=OrganizationSearch,
                ),
                CapabilityDescriptor(
                    id="sites.search",
                    summary=(
                        "List the clinics of health centers (FQHC sites) by city, county, ZIP code "
                        "or organization, with address, phone and the date each site was added."
                    ),
                    input_model=SiteSearch,
                ),
                CapabilityDescriptor(
                    id="grants.search",
                    summary=(
                        "Which health center grants and other HRSA grants does an organization "
                        "hold today, for how much each year and until when?"
                    ),
                    input_model=GrantSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, OrganizationSearch):
            return await self._organizations(options)
        if isinstance(options, SiteSearch):
            return await self._site_search(options)
        if isinstance(options, GrantSearch):
            return await self._grant_search(options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    # Files

    async def _file(
        self, memory: Memory, url: str, parse: Callable[[bytes], T]
    ) -> tuple[BulkFile, T]:
        async def build() -> tuple[BulkFile, T]:
            file = await read_file(
                self._http,
                self._settings,
                provider=self.provider_id,
                url=url,
                allowed_hosts=(_HOST,),
                max_bytes=_MAX_BYTES,
                # Two servers answer in turn. Each stamps its copy when it receives it.
                mirror_seconds=600,
            )
            rows = await asyncio.to_thread(parse, file.content)
            kept = BulkFile(b"", file.source_url, file.fetched_at, file.modified)
            del file
            free_memory()
            return kept, rows

        return await memory.remember(url, build)

    async def _report(self, kind: str) -> tuple[BulkFile, dict[str, _Report]]:
        """The newest yearly report. HRSA posts it in the summer after the year."""
        this_year = datetime.now(UTC).year
        for year in (this_year - 1, this_year - 2):
            try:
                return await self._file(
                    self._yearly,
                    _REPORT.format(kind=kind, year=year),
                    lambda content, year=year: _reports(content, kind, year),  # type: ignore[misc]
                )
            except UpstreamError as exc:
                if exc.upstream_status != 404:
                    raise
        raise UpstreamError("HRSA has no yearly health center report for the last two years")

    # Organizations

    async def _organizations(self, options: OrganizationSearch) -> AdapterResult:
        system = resolve_system(options.record_system) if options.record_system else None
        (site_file, sites), (main, awardees), (_, alikes) = await asyncio.gather(
            self._file(self._daily, _SITES, _sites), self._report("H80"), self._report("LAL")
        )
        reports = awardees | alikes
        grouped: dict[str, list[Row]] = defaultdict(list)
        for site in sites:
            grouped[site["org_id"]].append(site)
        terms = _terms(options.query) if options.query else []
        rows: list[Json] = []
        no_report = untested = 0
        for org_id, group in grouped.items():
            numbers = sorted({site["grant"] for site in group})
            report = next((reports[n] for n in numbers if n in reports), None)
            one = _Organization(org_id, group, numbers, report)
            head = group[0]
            if not (
                _fits(terms, head["org"], report.info.get("name", "") if report else "")
                and (options.state is None or head["org_state"] == options.state)
                and _same(options.city, head["org_city"])
                and (options.kind is None or options.kind in {_KINDS.get(n[:3]) for n in numbers})
            ):
                continue
            needs_report = (
                system or options.switched_record_system
                or options.min_limited_english_percent is not None
                or options.min_patients is not None or options.max_patients is not None
            )  # fmt: skip
            if report is None and needs_report:
                no_report += 1
                continue
            if report and not (fits := _report_fits(report, options, system)):
                untested += fits is None
                continue
            rows.append(_organization(one, site_file))
        if options.sort == "name":
            rows.sort(key=lambda row: str(row["name"]))
        else:
            rows.sort(key=lambda row: (-_number(row[options.sort]), str(row["name"])))
        page = rows[options.offset : options.offset + options.limit]
        years = sorted({str(report.year) for report in reports.values()})
        note = (
            "clinics counts active sites today. That can include mobile vans and offices without "
            "care, so read clinics_by_use and clinics_by_location_type. It is no count of staffed "
            "rooms or beds. Patients, staff, money and record system are what "
            f"the organization reported for {' and '.join(years)}. "
            "limited_english_patients are patients best served in a language other than English. "
            "fte is full-time equivalents and not a head count. hidden lists numbers that HRSA "
            "withholds: counts from 1 to 15 or numbers the organization marked as confidential. "
            "Only organizations with their main office in the asked state or city are here, so use "
            "sites.search for every clinic in a place. 340B participation is "
            "in hrsa-340b."
        )
        if no_report:
            note += f" {no_report} organizations without a yearly report could not be tested."
        if untested:
            note += (
                f" {untested} organizations with a report could not be tested, because HRSA "
                "withholds or lacks a number or an answer that this search needs. They are left "
                "out."
            )
        return self._result(
            {
                "organizations": [*page],
                "total": len(rows),
                "clinics_in_these_organizations": sum(int(_number(r["clinics"])) for r in rows),
                "record_systems": dict(
                    Counter(
                        str(name)
                        for row in rows
                        for name in (row["record_systems"] or ["not reported"])  # type: ignore[union-attr]
                    ).most_common(12)
                ),
                "note": note,
            },
            [site_file.source_url, main.source_url],
            [_organization_item(row) for row in page],
            options.offset,
            len(rows),
        )

    async def _site_search(self, options: SiteSearch) -> AdapterResult:
        file, sites = await self._file(self._daily, _SITES, _sites)
        terms = _terms(options.query) if options.query else []
        since = options.added_since.isoformat() if options.added_since else ""
        found = [
            site
            for site in sites
            if (options.state is None or site["state"] == options.state)
            and _same(options.city, site["city"])
            and _same(options.organization_id, site["org_id"])
            and _county(options.county, site["county"])
            and (options.zip_code is None or site["zip"].startswith(options.zip_code))
            and (not since or (_us_day(site["added"]) or "") >= since)
            and _fits(terms, site["site"], site["org"])
        ]
        if options.organization_id and not any(
            site["org_id"] == options.organization_id for site in sites
        ):
            raise InvalidOptions(
                f"No health center has organization_id {options.organization_id}. Take it from "
                "organizations.search"
            )
        if since:
            found.sort(key=lambda s: (_us_day(s["added"]) or "", s["site"]), reverse=True)
        else:
            found.sort(key=lambda s: (s["state"], s["city"], s["org"], s["site"]))
        page = [
            _site(site, file) for site in found[options.offset : options.offset + options.limit]
        ]
        items: list[Primitive] = [
            Place(
                id=f"{self.provider_id}:site-{n}-{row['organization_id']}",
                provider=self.provider_id,
                title=str(row["name"]),
                name=str(row["name"]),
                summary=f"Run by {row['organization']}",
                url=str(row["url"]),
                address=", ".join(
                    str(row[k]) for k in ("street", "city", "state", "zip") if row[k]
                ),
                attributes={k: row[k] for k in ("organization", "phone", "added", "location_type")},
            )
            for n, row in enumerate(page, options.offset)
        ]
        return self._result(
            {
                "sites": [*page],
                "total": len(found),
                "organizations": len({site["org_id"] for site in found}),
                "note": (
                    "Active sites today. added is the day HRSA approved the site, which can be "
                    "before or after it opened. location_type tells permanent, seasonal and mobile "
                    "sites apart. Group rows on organization_id to count organizations."
                ),
            },
            [file.source_url],
            items,
            options.offset,
            len(found),
        )

    # Grants

    async def _grant_search(self, options: GrantSearch) -> AdapterResult:
        (file, grants), (money, amounts) = await asyncio.gather(
            self._file(self._daily, _ACTIVE, _grants), self._file(self._daily, _AMOUNTS, _amounts)
        )
        names = _terms(options.recipient) if options.recipient else []
        code = (options.program or "").upper()
        by_code = code in {row["code"].upper() for row in grants}
        program = _terms(options.program) if options.program and not by_code else []
        low = (options.ends_from or date.min).isoformat()
        high = (options.ends_to or date.max).isoformat()
        found = [
            row
            for row in grants
            if (options.state is None or row["state"] == options.state)
            and _same(options.city, row["city"])
            and _same(options.grant_number, row["grant"])
            and _same(options.uei, row["uei"])
            and (not by_code or row["code"].upper() == code)
            and low <= row["end"][:10] <= high
            and _fits(names, row["grantee"])
            and _fits(program, row["program"])
        ]

        def latest(row: Row) -> float:
            years = amounts.get(row["grant"], {})
            return years[max(years)] if years else 0.0

        if options.sort == "end_date":
            found.sort(key=lambda row: (row["end"], row["grantee"]))
        else:
            found.sort(key=lambda row: (-latest(row), row["grantee"]))
        page = [
            _grant(row, amounts.get(row["grant"], {}), file, money)
            for row in found[options.offset : options.offset + options.limit]
        ]
        items: list[Primitive] = [
            Award(
                id=f"{self.provider_id}:{row['grant_number']}",
                provider=self.provider_id,
                title=f"{row['program']}: {row['recipient']}",
                summary=f"Runs from {row['start_date']} to {row['end_date']}",
                url=str(row["url"]),
                recipient_name=str(row["recipient"]),
                recipient_location=", ".join(str(row[k]) for k in ("city", "state") if row[k]),
                amount=_number(row["latest_amount"]) if row["latest_amount"] is not None else None,
                currency="USD",
                awarding_agency="Health Resources and Services Administration",
                attributes={
                    k: row[k] for k in ("grant_number", "uei", "latest_award_year", "end_date")
                },
            )
            for row in page
        ]
        unknown = sum(row["grant"] not in amounts for row in found)
        return self._result(
            {
                "grants": [*page],
                "total": len(found),
                "recipients": len({row["uei"] or row["grantee"] for row in found}),
                "note": (
                    "Grants that HRSA lists as active today. amounts_by_year is the money awarded "
                    "for each award year, and the newest year can still grow. The end date can be "
                    "extended. Money from other agencies is in usaspending."
                    + (
                        f" {unknown} of these grants have no amount in the award file."
                        if unknown
                        else ""
                    )
                ),
            },
            [file.source_url, money.source_url],
            items,
            options.offset,
            len(found),
        )

    def _result(
        self,
        data: dict[str, JsonValue],
        urls: list[str],
        items: Sequence[Primitive],
        offset: int,
        total: int,
    ) -> AdapterResult:
        end = offset + len(items)
        return AdapterResult(
            data=data,
            source_urls=urls,
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            primitives=[*items],
            cache_ttl_seconds=21_600,
        )


def _number(value: JsonValue) -> float:
    return float(value) if isinstance(value, (int, float)) else -1.0


def _report_fits(report: _Report, options: OrganizationSearch, system: str | None) -> bool | None:
    """Whether the report fits, or None when nothing rules it out but a value is missing."""
    patients, switched = report.numbers.get("patients"), report.records.get("switched")
    low, high = options.min_patients, options.max_patients
    least = options.min_limited_english_percent
    tests: list[bool | None] = []
    if system:
        tests.append(system in report.systems if report.systems else None)
    if options.switched_record_system:
        tests.append(switched == "Yes" if switched else None)
    if low is not None:
        tests.append(None if patients is None else patients >= low)
    if high is not None:
        tests.append(None if patients is None else patients <= high)
    if least is not None:
        tests.append(None if report.share is None else report.share >= least)
    return False if False in tests else None if None in tests else True


def _site_of(sites: Sequence[Row]) -> Json:
    """The first site that the clinics print, or else a page on another site."""
    read = [site_fields(site["website"].strip("-"), add_scheme=False) for site in sites]
    return next((one for key in read[0] for one in read if one[key]), read[0])


def _organization(one: _Organization, file: BulkFile) -> Json:
    head, report = one.sites[0], one.report
    info = report.info if report else {}
    kinds = sorted({_KINDS.get(number[:3], number[:3]) for number in one.grants})
    out: Json = {
        "organization_id": one.org_id,
        "name": head["org"],
        "kind": " and ".join(kinds),
        "street": head["org_street"] or None,
        "city": head["org_city"] or None,
        "state": head["org_state"] or None,
        "zip": head["org_zip"] or None,
        **_site_of(one.sites),
        "contact": info.get("director"),
        "contact_phone": info.get("phone"),
        "contact_email": info.get("email"),
        "clinics": len(one.sites),
        "clinics_by_use": dict(Counter(site["kind"] or "not given" for site in one.sites)),
        "clinics_by_location_type": dict(
            Counter(site["location"] or "not given" for site in one.sites)
        ),
        "clinic_states": [*sorted({site["state"] for site in one.sites} - {"", "XX"})],
        "report_year": report.year if report else None,
    }
    for _, _, name in _NUMBERS:
        value = report.numbers.get(name) if report else None
        out[name] = int(value) if value is not None and value.is_integer() else value
    out["limited_english_percent"] = report.share if report else None
    records = report.records if report else {}
    out |= {
        "record_systems": [*report.systems] if report else [],
        "record_system_as_reported": records.get("vendor"),
        "record_system_product": records.get("product"),
        "switched_record_system": {"Yes": True, "No": False}.get(records.get("switched", "")),
        "uses_more_than_one_system": {"Yes": True, "No": False}.get(records.get("several", "")),
        "hidden": sorted(report.hidden) if report else [],  # type: ignore[dict-item]
        "grant_numbers": [*one.grants],
        "sites_as_of": _us_day(head["file_day"]),
        "url": _ABOUT_REPORT if report else file.source_url,
    }
    return out


def _organization_item(row: Json) -> Primitive:
    place = ", ".join(str(row[k]) for k in ("city", "state") if row[k])
    patients = row["patients"]
    seen = f", {patients:,} patients in {row['report_year']}" if isinstance(patients, int) else ""
    day = f" on {row['sites_as_of']}" if row["sites_as_of"] else ""
    return Organization(
        id=f"hrsa-health-centers:{row['organization_id']}",
        provider="hrsa-health-centers",
        title=str(row["name"]),
        name=str(row["name"]),
        summary=f"{row['clinics']} active sites{day}{seen}",
        url=str(row["url"]),
        identifiers={"bhcmis": str(row["organization_id"])},
        location=place or None,
        website=str(row["website"]) if row["website"] else None,
        industry="Community health center",
        attributes={
            k: row[k]
            for k in (
                "kind", "clinics", "patients", "limited_english_percent", "physicians_fte",
                "record_systems", "report_year", "clinics_by_use", "hidden", "sites_as_of",
            )
        }
        | {k: row[k] for k in ("web_page", "website_text") if row[k]},
    )  # fmt: skip


def _site(site: Row, file: BulkFile) -> Json:
    hours = site["hours"]
    return {
        "name": site["site"],
        "organization": site["org"],
        "organization_id": site["org_id"],
        "kind": _KINDS.get(site["grant"][:3]),
        "street": site["street"] or None,
        "city": site["city"] or None,
        "state": site["state"] or None,
        "zip": site["zip"] or None,
        "county": site["county"] or None,
        "phone": site["phone"] or None,
        **_site_of([site]),
        "npi": site["npi"] or None,
        "hours_per_week": float(hours) if hours.replace(".", "").isdigit() else None,
        "location_type": site["location"] or None,
        "setting": site["setting"] or None,
        "use": site["kind"] or None,
        "added": _us_day(site["added"]),
        "grant_number": site["grant"],
        "as_of": _us_day(site["file_day"]),
        "url": file.source_url,
    }


def _grant(row: Row, years: dict[int, float], file: BulkFile, money: BulkFile) -> Json:
    last = max(years) if years else None
    link = row["abstract"] if row["abstract"].startswith("https://") else file.source_url
    return {
        "grant_number": row["grant"],
        "program": row["program"],
        "program_code": row["code"],
        "program_area": row["area"],
        "description": row["purpose"][:600] or None,
        "recipient": row["grantee"],
        "uei": row["uei"] or None,
        "street": row["street"] or None,
        "city": row["city"] or None,
        "state": row["state"] or None,
        "zip": row["zip"] or None,
        "county": row["county"] or None,
        "start_date": row["start"][:10] or None,
        "end_date": row["end"][:10] or None,
        "latest_award_year": last,
        "latest_amount": years[last] if last is not None else None,
        "amounts_by_year": {str(year): years[year] for year in sorted(years)[-6:]},
        "as_of": row["file_day"][:10] or None,
        "url": link,
        "amount_source": money.source_url if years else None,
    }


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [HealthCentersAdapter(settings, http)]
