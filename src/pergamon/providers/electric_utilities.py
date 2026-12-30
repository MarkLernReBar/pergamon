"""Electric utilities with customers, sales, revenue and peak demand, from form EIA-861.

Every utility and power seller in the United States files this form once a year. The Public Utility
Data Liberation project keeps an unchanged copy of the yearly files on Zenodo, a public archive.
This module finds the newest copy there and reads five of its workbooks.

A utility can deliver power that another company sells. ``customers_connected`` counts the homes
and businesses on its wires. ``customers_supplied`` counts those that buy the power itself.
"""

from __future__ import annotations

import asyncio
import io
import re
import zipfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal, NamedTuple, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.banks import US_STATES
from pergamon.company_names import WantedName
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.workbook_rows import sheet_rows

HOST = "zenodo.org"
_API = f"https://{HOST}/api/records"
# Zenodo keeps this number for every later version of the archive.
_CONCEPT = "4127028"
_FORM = "https://www.eia.gov/electricity/data/eia861/"
_PROVIDER = "electric-utilities"
_MAX_BYTES = 60_000_000
# The 2025 files name about 3,300 utilities and sellers.
_LEAST_UTILITIES = 1_500
# 99999 is an estimate for a whole state and 88888 is a seller that EIA does not name.
_NOT_A_COMPANY = {"99999", "88888"}
_MOST_COUNTIES = 40

Ownership = Literal[
    "Investor Owned",
    "Cooperative",
    "Municipal",
    "Political Subdivision",
    "State",
    "Federal",
    "Retail Power Marketer",
    "Community Choice Aggregator",
    "Behind the Meter",
    "Wholesale Power Marketer",
    "Transmission",
    "Municipal Mktg Authority",
]
Sort = Literal["customers", "revenue", "sales", "peak_demand", "name"]
Facts = dict[str, JsonValue]


class UtilitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Search electric utilities, cooperatives, city power departments and power sellers."""

    name: str | None = Field(default=None, min_length=2, max_length=120)
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Z]{2}$",
        description="Two letters. Customers, sales and revenue then cover this state only.",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="A county that the utility serves. Needs state. Several utilities can serve "
        "parts of one county.",
    )
    ownership: Ownership | None = Field(
        default=None,
        description="Retail Power Marketer sells power over the wires of others. Behind the Meter "
        "owns solar panels on the roofs of its customers.",
    )
    min_customers: int | None = Field(default=None, ge=0, le=100_000_000)
    max_customers: int | None = Field(default=None, ge=0, le=100_000_000)
    min_revenue_usd: int | None = Field(default=None, ge=0, le=1_000_000_000_000)
    max_revenue_usd: int | None = Field(default=None, ge=0, le=1_000_000_000_000)
    min_peak_megawatts: float | None = Field(default=None, ge=0, le=1_000_000)
    max_peak_megawatts: float | None = Field(default=None, ge=0, le=1_000_000)
    sort: Sort = "customers"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check_filters(self) -> UtilitySearch:
        if self.county and not self.state:
            raise ValueError("county needs a state, because county names repeat")
        if self.state and self.state not in {*US_STATES.values(), "PR", "GU", "VI", "AS", "MP"}:
            raise ValueError("state is not a state or territory of the United States")
        for what in ("customers", "revenue_usd", "peak_megawatts"):
            low, high = getattr(self, f"min_{what}"), getattr(self, f"max_{what}")
            if low is not None and high is not None and low > high:
                raise ValueError(f"min_{what} is larger than max_{what}")
        return self


class _Sales(NamedTuple):
    """One line of one utility in one state. None stands for a number that is not given."""

    state: str
    part: str
    revenue: float | None  # thousand dollars
    megawatthours: float | None
    customers: float | None


class _Utility:
    def __init__(self, number: str, name: str) -> None:
        self.number = number
        self.name = name
        self.ownership = ""
        self.short_form = False
        self.sales: list[_Sales] = []
        self.counties: dict[str, set[str]] = defaultdict(set)
        self.home_state = ""
        self.summer: float | None = None
        self.winter: float | None = None
        self.generated: float | None = None
        self.activities: list[str] = []

    @property
    def peak(self) -> float | None:
        return max((peak for peak in (self.summer, self.winter) if peak is not None), default=None)

    @property
    def states(self) -> set[str]:
        return {line.state for line in self.sales} | set(self.counties) | {self.home_state} - {""}


class _Year(NamedTuple):
    year: int
    utilities: tuple[_Utility, ...]
    page: str
    file: str


def _amount(text: str | None) -> float | None:
    """The form writes a full stop for a number that was not reported."""
    try:
        return float(text) if text and text != "." else None
    except ValueError as exc:
        raise UpstreamError(f"EIA-861 has {str(text)[:20]!r} where a number belongs") from exc


def _total(values: Sequence[float | None]) -> float | None:
    given = [value for value in values if value is not None]
    return sum(given) if given else None


_WHO = ("Data Year", "Utility Number", "Utility Name")
_ACTIVITIES = {
    "Generation": "generates power",
    "Transmission": "runs transmission lines",
    "Distribution": "runs local lines",
    "Retail Marketing": "sells power to homes and businesses of others",
    "Wholesale Marketing": "sells power to other utilities",
}


def parse_year(packed: bytes, year: int) -> list[_Utility]:
    """Every utility in the files of one year."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(packed))
    except zipfile.BadZipFile as exc:
        raise UpstreamError("The EIA-861 archive is not a ZIP file") from exc
    found: dict[str, _Utility] = {}

    def table(name: str, columns: Sequence[str], sheet: str | None) -> list[dict[str, str]]:
        file = f"{name}_{year}.xlsx"
        part = next((one for one in archive.infolist() if one.filename.endswith(file)), None)
        if part is None or part.file_size > _MAX_BYTES:
            raise UpstreamError(f"The EIA-861 archive has no readable {file}")
        rows = sheet_rows(archive.read(part), (*_WHO, *columns), title=file, sheet=sheet)
        # Footnotes stand below the rows.
        return [
            row
            for row in rows
            if row["Data Year"] == str(year) and row["Utility Number"] not in _NOT_A_COMPANY
        ]

    def utility(row: Mapping[str, str]) -> _Utility:
        number = row["Utility Number"]
        # "City of Aberdeen - (MS)" repeats the state.
        name = re.sub(r"\s*-\s*\([A-Z]{2}\)$", "", row["Utility Name"])
        return found.setdefault(number, _Utility(number, name))

    with archive:
        for sheet in ("States", "Territories"):
            columns = ("Part", "State", "Ownership", "Thousand Dollars 5", "Count 5")
            for row in table("Sales_Ult_Cust", columns, sheet):
                one = utility(row)
                one.ownership = one.ownership or row["Ownership"]
                one.sales.append(
                    _Sales(
                        row["State"],
                        row["Part"],
                        _amount(row["Thousand Dollars 5"]),
                        _amount(row["Megawatthours 5"]),
                        _amount(row["Count 5"]),
                    )
                )
        columns = (
            "State",
            "Ownership",
            "Total Revenue (Thousand Dollars)",
            "Total Sales (MWh)",
            "Total Customers",
        )
        for row in table("Short_Form", columns, None):
            one = utility(row)
            if one.sales:
                continue  # The long form of the same utility says more.
            one.short_form = True
            one.ownership = one.ownership or row["Ownership"]
            one.sales.append(
                _Sales(row["State"], "A", *(_amount(row[column]) for column in columns[2:]))
            )
        for sheet in ("States", "Territories"):
            peaks = ("Summer Peak Demand", "Winter Peak Demand", "Net Generation")
            for row in table("Operational_Data", ("State", "Ownership Type", *peaks), sheet):
                one = utility(row)
                one.home_state = row["State"]
                one.ownership = one.ownership or row["Ownership Type"]
                one.summer, one.winter, one.generated = (_amount(row[name]) for name in peaks)
            for row in table("Utility_Data", ("State", "Ownership Type", *_ACTIVITIES), sheet):
                one = utility(row)
                one.home_state = one.home_state or row["State"]
                one.ownership = one.ownership or row["Ownership Type"]
                one.activities = [words for name, words in _ACTIVITIES.items() if row[name] == "Y"]
        for row in table("Service_Territory", ("State", "County"), None):
            utility(row).counties[row["State"]].add(row["County"])
    if len(found) < _LEAST_UTILITIES:
        raise UpstreamError("The EIA-861 files name far fewer utilities than usual")
    return list(found.values())


class _Figures(NamedTuple):
    customers: float | None
    connected: float | None
    supplied: float | None
    revenue_usd: float | None
    megawatthours: float | None


def _figures(utility: _Utility, state: str | None) -> _Figures:
    lines = [line for line in utility.sales if state in (None, line.state)]
    # Part A is wires and power together, B power alone, C wires alone, D power with all fees.
    connected = _total([line.customers for line in lines if line.part in "AC"])
    supplied = _total([line.customers for line in lines if line.part in "ABD"])
    revenue = _total([line.revenue for line in lines])
    return _Figures(
        connected or supplied,
        connected,
        supplied,
        None if revenue is None else round(revenue * 1000),
        _total([line.megawatthours for line in lines if line.part in "ABD"]),
    )


def _whole(value: float | None) -> int | None:
    return None if value is None else round(value)


def _facts(utility: _Utility, state: str | None, year: int) -> Facts:
    figures = _figures(utility, state)
    counties = sorted(
        f"{county}, {code}"
        for code, names in utility.counties.items()
        if state in (None, code)
        for county in names
    )
    facts: Facts = {
        "utility": utility.name,
        "eia_utility_number": utility.number,
        "ownership": utility.ownership or None,
        "states": cast(JsonValue, sorted(utility.states)),
        "figures_cover": state or "all states",
        "year": year,
        "customers_connected": _whole(figures.connected),
        "customers_supplied": _whole(figures.supplied),
        "revenue_usd": _whole(figures.revenue_usd),
        "sales_megawatthours": _whole(figures.megawatthours),
        "summer_peak_megawatts": utility.summer,
        "winter_peak_megawatts": utility.winter,
        "net_generation_megawatthours": _whole(utility.generated),
        "activities": cast(JsonValue, utility.activities) or None,
        "counties_served": len(counties) or None,
        "counties": cast(JsonValue, counties[:_MOST_COUNTIES]) or None,
    }
    return {name: value for name, value in facts.items() if value is not None}


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold().replace("'", "")))


def _county(text: str) -> str:
    return re.sub(r" (?:county|parish|borough|census area|municipality)$", "", _plain(text))


def _within(value: float | None, low: float | None, high: float | None) -> bool:
    if low is None and high is None:
        return True
    return value is not None and (low is None or value >= low) and (high is None or value <= high)


def _chosen(utilities: Sequence[_Utility], options: UtilitySearch) -> list[_Utility]:
    wanted, county = WantedName(options.name or ""), _county(options.county or "")
    found = []
    for utility in utilities:
        if (
            wanted.rank(utility.name) is None
            or options.ownership
            and utility.ownership != options.ownership
            or options.state
            and options.state not in utility.states
            or county
            and county not in map(_county, utility.counties.get(str(options.state), ()))
        ):
            continue
        figures = _figures(utility, options.state)
        if (
            _within(figures.customers, options.min_customers, options.max_customers)
            and _within(figures.revenue_usd, options.min_revenue_usd, options.max_revenue_usd)
            and _within(utility.peak, options.min_peak_megawatts, options.max_peak_megawatts)
        ):
            size = {
                "customers": figures.customers,
                "revenue": figures.revenue_usd,
                "sales": figures.megawatthours,
                "peak_demand": utility.peak,
                "name": None,
            }[options.sort]
            found.append((-(size or 0), utility.name, utility.number, utility))
    return [row[3] for row in sorted(found, key=lambda row: row[:3])]


def _organization(facts: Facts) -> Primitive:
    name, number = str(facts["utility"]), str(facts["eia_utility_number"])
    customers = facts.get("customers_connected") or facts.get("customers_supplied")
    size = f"{customers:,} customers" if isinstance(customers, int) else "No customers reported"
    return Organization(
        id=f"{_PROVIDER}:{number}",
        provider=_PROVIDER,
        title=name,
        name=name,
        industry="Electric utility",
        identifiers={"eia_utility_number": number},
        location=", ".join(cast(list[str], facts["states"])) or None,
        summary=f"{size} in {facts['year']}, {facts['figures_cover']}.",
        attributes=facts,
    )


class ElectricUtilitiesAdapter(SourceAdapter):
    provider_id = _PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=_PROVIDER,
            name="US Electric Utilities",
            description=(
                "Every electric utility, power cooperative, city power department and retail "
                "power seller in the United States with customers, revenue, sales, peak demand "
                "and the counties it serves. From the yearly form EIA-861."
            ),
            homepage=f"https://{HOST}/records/{_CONCEPT}",
            license="U.S. Government public domain",
            attribution=(
                "U.S. Energy Information Administration, form EIA-861. Archived by Catalyst "
                "Cooperative (PUDL) on Zenodo"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="utilities.search",
                    summary=(
                        "Find electric utilities by size, state, county or ownership. Gives "
                        "customers, revenue, megawatt-hours sold, peak megawatts and counties "
                        "served."
                    ),
                    input_model=UtilitySearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"utilities.search"}

    async def _newest(self) -> tuple[int, str, str]:
        """The year, download address and page of the newest archive."""
        result = await self._http.get(
            _API,
            allowed_hosts=(HOST,),
            params={"q": f"conceptrecid:{_CONCEPT}", "size": "1", "sort": "mostrecent"},
        )
        ensure_success(result, provider=_PROVIDER)
        try:
            record: Any = cast(Any, result.json())["hits"]["hits"][0]
            if str(record["conceptrecid"]) != _CONCEPT:
                raise UpstreamError("Zenodo sent a different archive")
            years = {
                int(match[1]): str(file["links"]["self"])
                for file in record["files"]
                if (match := re.fullmatch(r"eia861-(\d{4})\.zip", str(file["key"])))
            }
            year = max(years)
            return year, years[year], f"https://{HOST}/records/{int(record['id'])}"
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise UpstreamError("Zenodo did not list the EIA-861 archive as expected") from exc

    async def _year(self) -> _Year:
        async def build() -> _Year:
            year, url, page = await self._newest()
            file = await read_file(
                self._http,
                self._settings,
                provider=_PROVIDER,
                url=url,
                allowed_hosts=(HOST,),
                max_bytes=_MAX_BYTES,
                whole=True,
            )
            utilities = await asyncio.to_thread(parse_year, file.content, year)
            free_memory()
            return _Year(year, tuple(utilities), page, file.source_url)

        return await self._memory.remember("year", build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if not isinstance(options, UtilitySearch):
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        read = await self._year()
        found = _chosen(read.utilities, options)
        rows = [
            _facts(utility, options.state, read.year)
            for utility in found[options.offset : options.offset + options.limit]
        ]
        end = options.offset + len(rows)
        return AdapterResult(
            data={
                "utilities": cast(JsonValue, rows),
                "count": len(rows),
                "total": len(found),
                "year": read.year,
                "form": _FORM,
                "note": "customers_connected are homes and businesses on the utility's wires. "
                "customers_supplied buy the power itself, which can be another company's in "
                "states with a choice. Peak demand and generation always cover the whole "
                "company. Small utilities file a short form without peak demand. A missing "
                "figure was not reported. The form has no address, phone or contact.",
            },
            primitives=[_organization(row) for row in rows],
            source_urls=[read.page, read.file],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [ElectricUtilitiesAdapter(settings, http)]
