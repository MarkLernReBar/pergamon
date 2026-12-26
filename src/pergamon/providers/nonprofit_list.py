"""Nonprofits of a state by city, size and field, from the list of exempt organizations.

The IRS posts one CSV for each state every month. It is the only public list that answers "which
nonprofits in this city have more than a million dollars in revenue" without a name. Officers and
vendors are in the tax returns of the same provider.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from datetime import date
from typing import Literal, get_args

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, read_file
from pergamon.providers.nonprofit_filings import NonprofitFilingsAdapter

HOST = "www.irs.gov"
_PAGE_URL = (
    "https://www.irs.gov/charities-non-profits/"
    "exempt-organizations-business-master-file-extract-eo-bmf"
)
_MAX_BYTES = 150_000_000
_STATES = frozenset(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA PR RI SC SD TN TX UT VT VA WA WV WI WY".split()
)
_COLUMNS = (
    "EIN",
    "NAME",
    "STREET",
    "CITY",
    "STATE",
    "ZIP",
    "SUBSECTION",
    "RULING",
    "FOUNDATION",
    "TAX_PERIOD",
    "ASSET_AMT",
    "INCOME_AMT",
    "REVENUE_AMT",
    "NTEE_CD",
    "SORT_NAME",
)
# The first letter of the National Taxonomy of Exempt Entities.
_FIELDS = {
    "arts": "A",
    "education": "B",
    "environment": "C",
    "animals": "D",
    "health_care": "E",
    "mental_health": "F",
    "diseases": "G",
    "medical_research": "H",
    "crime_and_legal": "I",
    "employment": "J",
    "food_and_farming": "K",
    "housing": "L",
    "disaster_relief": "M",
    "sports_and_recreation": "N",
    "youth_development": "O",
    "human_services": "P",
    "international": "Q",
    "civil_rights": "R",
    "community_improvement": "S",
    "grantmaking": "T",
    "science": "U",
    "social_science": "V",
    "public_benefit": "W",
    "religion": "X",
    "mutual_benefit": "Y",
    "unknown": "Z",
}
FieldOfWork = Literal[
    "arts",
    "education",
    "environment",
    "animals",
    "health_care",
    "mental_health",
    "diseases",
    "medical_research",
    "crime_and_legal",
    "employment",
    "food_and_farming",
    "housing",
    "disaster_relief",
    "sports_and_recreation",
    "youth_development",
    "human_services",
    "international",
    "civil_rights",
    "community_improvement",
    "grantmaking",
    "science",
    "social_science",
    "public_benefit",
    "religion",
    "mutual_benefit",
    "unknown",
]
assert set(get_args(FieldOfWork)) == set(_FIELDS)
_KINDS = {
    "charity": "03",
    "social_welfare": "04",
    "labor_or_farm": "05",
    "business_league": "06",
    "social_club": "07",
    "fraternal": "08",
    "employee_benefit": "09",
    "credit_union": "14",
    "veterans": "19",
}
Kind = Literal[
    "charity",
    "social_welfare",
    "labor_or_farm",
    "business_league",
    "social_club",
    "fraternal",
    "employee_benefit",
    "credit_union",
    "veterans",
]
assert set(get_args(Kind)) == set(_KINDS)
_PRIVATE = ("02", "03", "04")
Row = dict[str, str]


class OrganizationSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str = Field(
        pattern=r"^[A-Za-z]{2}$",
        description="State of the mailing address, such as OH. PR and DC work too.",
    )
    city: str | None = Field(default=None, min_length=2, max_length=60)
    zip_prefix: str | None = Field(default=None, pattern=r"^\d{3,5}$")
    name: str | None = Field(
        default=None, min_length=2, max_length=100, description="Words in the name, in any order."
    )
    field_of_work: FieldOfWork | None = Field(
        default=None, description="What the organization does, by the IRS activity code."
    )
    activity_code: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]\d{0,2}$",
        description="Start of an NTEE code, such as E22 for general hospitals or P for services.",
    )
    kind: Kind | None = Field(
        default=None, description="Tax status. A charity is a 501(c)(3), foundations included."
    )
    private_foundation: bool | None = Field(
        default=None, description="Only private foundations, or leave them out with false."
    )
    min_revenue: int | None = Field(
        default=None, ge=0, le=10**12, description="Dollars a year on the last return processed."
    )
    max_revenue: int | None = Field(default=None, ge=0, le=10**12)
    min_assets: int | None = Field(default=None, ge=0, le=10**12)
    exempt_since: date | None = Field(
        default=None,
        description="Only organizations with a tax exemption letter of this month or later.",
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=500_000)

    @field_validator("state")
    @classmethod
    def known_state(cls, value: str) -> str:
        if value.upper() not in _STATES:
            raise ValueError(f"The IRS has no file for {value}. Use a state code such as OH")
        return value.upper()

    @model_validator(mode="after")
    def check_range(self) -> OrganizationSearch:
        if None not in (self.min_revenue, self.max_revenue) and (
            (self.min_revenue or 0) > (self.max_revenue or 0)
        ):
            raise ValueError("min_revenue is larger than max_revenue")
        return self

    @property
    def by_revenue(self) -> bool:
        return self.min_revenue is not None or self.max_revenue is not None

    def fits(self, row: Row) -> bool:
        """Every filter but the revenue range."""
        words = _words(f"{row['NAME']} {row['SORT_NAME']}")
        code = row["NTEE_CD"].upper()
        assets = _dollars(row["ASSET_AMT"])
        return (
            (self.city is None or _words(self.city) == _words(row["CITY"]))
            and row["ZIP"].startswith(self.zip_prefix or "")
            and set(_words(self.name or "")) <= set(words)
            and code.startswith(_FIELDS[self.field_of_work] if self.field_of_work else "")
            and code.startswith((self.activity_code or "").upper())
            and (self.kind is None or row["SUBSECTION"].zfill(2) == _KINDS[self.kind])
            and self.private_foundation in (None, row["FOUNDATION"].zfill(2) in _PRIVATE)
            and (self.min_assets is None or (assets or 0) >= self.min_assets)
            and (self.exempt_since is None or row["RULING"] >= f"{self.exempt_since:%Y%m}")
        )

    def pays(self, revenue: int | None) -> bool:
        if not self.by_revenue:
            return True
        return revenue is not None and (
            (self.min_revenue or 0) <= revenue <= (self.max_revenue or 10**13)
        )


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.casefold().replace("'", ""))


def _dollars(text: str) -> int | None:
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def _month(text: str) -> str | None:
    return f"{text[:4]}-{text[4:]}" if re.fullmatch(r"[12]\d{3}(0[1-9]|1[0-2])", text) else None


def _pick(content: bytes, options: OrganizationSearch) -> tuple[list[Row], int, int]:
    """Matching rows, the number of rows in the file, and matches without a revenue figure."""
    reader = csv.DictReader(io.StringIO(content.decode("utf-8", "replace")))
    if missing := [name for name in _COLUMNS if name not in (reader.fieldnames or ())]:
        raise UpstreamError(f"The IRS list has changed. Missing columns: {', '.join(missing)}")
    kept: list[Row] = []
    read = blank = 0
    for raw in reader:
        row = {name: (raw.get(name) or "").strip() for name in _COLUMNS}
        read += 1
        if row["STATE"] != options.state or not re.fullmatch(r"\d{9}", row["EIN"]):
            continue
        if not options.fits(row):
            continue
        revenue = _dollars(row["REVENUE_AMT"])
        # The file writes zero for the many that send only a postcard, and nothing for others.
        blank += not revenue
        if options.pays(revenue):
            kept.append(row)
    if not read:
        raise UpstreamError("The IRS list is empty, so this is not evidence that none exists")
    # Private foundations have no revenue here, so their assets put them in order.
    kept.sort(
        key=lambda row: (
            -(_dollars(row["REVENUE_AMT"]) or 0),
            -(_dollars(row["ASSET_AMT"]) or 0),
            row["EIN"],
        )
    )
    return kept, read, blank


def _facts(row: Row) -> dict[str, JsonValue]:
    code = row["NTEE_CD"].upper()
    letter = code[:1]
    kinds = {number: name for name, number in _KINDS.items()}
    section = row["SUBSECTION"].zfill(2)
    street = row["STREET"]
    facts: dict[str, JsonValue] = {
        "name": row["NAME"],
        "second_name": row["SORT_NAME"],
        "ein": row["EIN"],
        "address": f"{street}, {row['CITY']}, {row['STATE']} {row['ZIP'].removesuffix('-0000')}",
        "city": row["CITY"],
        "state": row["STATE"],
        "revenue": _dollars(row["REVENUE_AMT"]),
        "assets": _dollars(row["ASSET_AMT"]),
        "gross_receipts": _dollars(row["INCOME_AMT"]),
        "figures_for_year_ending": _month(row["TAX_PERIOD"]),
        "field_of_work": next((name for name, key in _FIELDS.items() if key == letter), None),
        "activity_code": code,
        "kind": kinds.get(section),
        "tax_section": f"501(c)({int(section)})" if section.isdigit() else None,
        "private_foundation": row["FOUNDATION"].zfill(2) in _PRIVATE,
        "exempt_since": _month(row["RULING"]),
    }
    return {name: value for name, value in facts.items() if value not in (None, "")}


class NonprofitAdapter(NonprofitFilingsAdapter):
    """The tax returns, with the list of every exempt organization beside them."""

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._lists = Memory()
        super().__init__(settings, http)

    def primitive_capabilities(self) -> set[str]:
        return super().primitive_capabilities() | {"organizations.search"}

    def describe(self) -> ProviderDescriptor:
        base = super().describe()
        added = CapabilityDescriptor(
            id="organizations.search",
            summary=(
                "Which nonprofits, charities or foundations in this city or state have more than "
                "this revenue? List them by place, size, field of work and new exemptions."
            ),
            input_model=OrganizationSearch,
        )
        return base.model_copy(update={"capabilities": (*base.capabilities, added)})

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "organizations.search" and isinstance(options, OrganizationSearch):
            return await self._list(options)
        return await super().execute(capability_id, options, request_id=request_id)

    async def _list(self, options: OrganizationSearch) -> AdapterResult:
        url = f"https://{HOST}/pub/irs-soi/eo_{options.state.lower()}.csv"

        async def build() -> BulkFile:
            return await read_file(
                self._http,
                self._settings,
                provider=self.provider_id,
                url=url,
                allowed_hosts=(HOST,),
                max_bytes=_MAX_BYTES,
                whole=True,
            )

        file = await self._lists.remember(options.state, build)
        rows, read, blank = await asyncio.to_thread(_pick, file.content, options)
        shown = [_facts(row) for row in rows[options.offset : options.offset + options.limit]]
        end = options.offset + len(shown)
        posted = file.modified.date().isoformat() if file.modified else None
        notes = [
            "Revenue is from the last return the IRS processed. See figures_for_year_ending. The "
            "address is for mail and can be that of an officer or an accountant."
        ]
        if blank:
            notes.append(
                f"{blank:,} that fit the other filters show zero or no revenue here. Small ones "
                "send only a postcard, churches need not file, and private foundations have no "
                "revenue in this list, only assets and gross_receipts."
            )
        if options.exempt_since:
            notes.append(
                "exempt_since is the month of the IRS letter on file. An old organization with a "
                "new letter is listed too. The list is monthly, so the newest are missing."
            )
        if not rows:
            notes.append("No organization on this list fits every filter.")
        data: dict[str, JsonValue] = {
            "organizations": [*shown],
            "count": len(shown),
            "total": len(rows),
            "list_date": posted,
            "organizations_in_the_state_file": read,
            "note": " ".join(notes),
        }
        return AdapterResult(
            data=data,
            primitives=[
                Organization(
                    id=f"{self.provider_id}:{facts['ein']}",
                    provider=self.provider_id,
                    title=str(facts["name"]),
                    name=str(facts["name"]),
                    headquarters=str(facts["address"]),
                    location=str(facts["address"]),
                    url=url,
                    identifiers={"ein": str(facts["ein"])},
                    attributes=facts,
                )
                for facts in shown
            ],
            source_urls=[url, _PAGE_URL],
            page=Page(total=len(rows), next_cursor=str(end) if end < len(rows) else None),
            attribution="Internal Revenue Service, Exempt Organizations Business Master File",
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [NonprofitAdapter(settings, http)]
