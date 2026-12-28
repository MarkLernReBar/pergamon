"""Federal registers that answer sales questions about plants, care, aircraft and bids.

- ``epa-plants``: regulated sites, plants that report toxic chemicals, and what they release.
- ``cms-care-compare``: hospital star ratings and nursing home beds, owners and fines.
- ``cms-open-payments``: what drug and device companies paid a clinician.
- ``faa-aircraft``: aircraft registered to companies, read from a local copy of the register.
- ``sam-gov``: open federal bids and registered contractors. Needs a free key.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import CANDIDATE_NOTE, WantedName
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    ProviderNotConfigured,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Event, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.lakehouse import (
    FAA_AIRCRAFT_PARQUET,
    note_local_copy,
    query_faa_aircraft,
    query_faa_owners,
)
from pergamon.providers.table_query import Filter, duckdb_where
from pergamon.providers.utils import as_list, as_object, site_fields

Row = dict[str, JsonValue]
_STATE = r"^[A-Za-z]{2}$"
# Values go into a path on EPA's service, where a slash would change the question.
_PLAIN = r"^[^/\\?#%]+$"


def _object(value: JsonValue) -> Row:
    """SAM.gov sends null for a section a company did not fill in."""
    return value if isinstance(value, dict) else {}


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _text(value: JsonValue) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _number(value: JsonValue) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        return float(cast("str | int | float", value))
    except (TypeError, ValueError):
        return None


def _whole(value: JsonValue) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _address(*parts: JsonValue) -> str | None:
    return ", ".join(part for raw in parts if (part := _text(raw))) or None


def _organization(
    provider: str, key: str, name: str, facts: Row, ids: dict[str, str], url: str | None = None
) -> Organization:
    address = facts.get("address")
    return Organization(
        id=f"{provider}:{key}",
        provider=provider,
        title=name[:300],
        name=name[:300],
        headquarters=address if isinstance(address, str) else None,
        identifiers=ids,
        url=url,
        attributes=facts,
    )


# --- EPA ---------------------------------------------------------------------------------------

_EPA_HOST = "data.epa.gov"
_EPA_API = f"https://{_EPA_HOST}/dmapservice"
_EPA_TIMEOUT_SECONDS = 60.0
# Form R reports the most a plant held on site as a range code.
_ON_SITE_POUNDS = {
    "01": "0 to 99",
    "02": "100 to 999",
    "03": "1,000 to 9,999",
    "04": "10,000 to 99,999",
    "05": "100,000 to 999,999",
    "06": "1,000,000 to 9,999,999",
    "07": "10,000,000 to 49,999,999",
    "08": "50,000,000 to 99,999,999",
    "09": "100,000,000 to 499,999,999",
    "10": "500,000,000 to 999,999,999",
    "11": "1 billion or more",
}


_NAME_ROWS = 2_000


class FacilitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(default=None, min_length=3, max_length=100, pattern=_PLAIN)
    state: str | None = Field(default=None, pattern=_STATE)
    city: str | None = Field(default=None, min_length=2, max_length=60, pattern=_PLAIN)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check_scope(self) -> FacilitySearch:
        if not self.zip_code and not (self.state and (self.name or self.city)):
            raise ValueError("Give a ZIP, or a state with a name or city")
        return self


class PlantSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None, min_length=3, max_length=100, pattern=_PLAIN, description="Plant name."
    )
    parent: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        pattern=_PLAIN,
        description="Parent company, such as Tyson. Finds plants that trade under other names.",
    )
    state: str | None = Field(default=None, pattern=_STATE)
    city: str | None = Field(default=None, min_length=2, max_length=60, pattern=_PLAIN)
    chemical: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        pattern=_PLAIN,
        description="Only plants that reported this chemical, such as nickel or ammonia.",
    )
    year: int | None = Field(
        default=None,
        ge=1987,
        le=2100,
        description="Reporting year for chemical. Defaults to the latest year EPA has published.",
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check_scope(self) -> PlantSearch:
        if not any((self.name, self.parent, self.state, self.chemical)):
            raise ValueError("Give a name, parent, state or chemical")
        if self.year is not None and not self.chemical:
            raise ValueError("year applies only with chemical")
        return self


class PlantChemicals(BaseModel, extra="forbid", str_strip_whitespace=True):
    tri_facility_id: str = Field(
        pattern=r"^[0-9A-Za-z]{10,20}$", description="From plants.search, such as 48184CLMCN3720S."
    )
    year: int | None = Field(
        default=None, ge=1987, le=2100, description="Defaults to the plant's latest report."
    )


class EpaPlantsAdapter(SourceAdapter):
    provider_id = "epa-plants"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"facilities.search", "plants.search", "plants.chemicals"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="EPA Facilities and Toxics Release Inventory",
            description=(
                "Find US factories and other regulated sites by company, parent or state, and "
                "the chemicals each plant uses and releases."
            ),
            homepage="https://www.epa.gov/enviro",
            license="U.S. Government public domain",
            attribution="U.S. Environmental Protection Agency (Envirofacts)",
            capabilities=(
                CapabilityDescriptor(
                    id="plants.search",
                    summary=(
                        "Find manufacturing plants by name, parent company, state or a chemical "
                        "they reported to EPA."
                    ),
                    input_model=PlantSearch,
                ),
                CapabilityDescriptor(
                    id="plants.chemicals",
                    summary=(
                        "List the chemicals one plant reported and the pounds it released to air, "
                        "water and land in a year."
                    ),
                    input_model=PlantChemicals,
                ),
                CapabilityDescriptor(
                    id="facilities.search",
                    summary=(
                        "Find any EPA regulated site by company name, city or ZIP, with its "
                        "address and registry ID."
                    ),
                    input_model=FacilitySearch,
                ),
            ),
        )

    async def _rows(self, path: str) -> tuple[list[Row], HttpResult]:
        response = await self._http.get(
            f"{_EPA_API}/{path}/json",
            allowed_hosts=(_EPA_HOST,),
            timeout_seconds=_EPA_TIMEOUT_SECONDS,
        )
        ensure_success(response, provider=self.provider_id)
        payload = response.json()
        if not isinstance(payload, list):
            reason = as_object(payload).get("error") if isinstance(payload, dict) else None
            raise UpstreamError(f"EPA returned no table{f': {reason}' if reason else ''}")
        return [as_object(row) for row in payload], response

    @staticmethod
    def _path(table: str, filters: list[tuple[str, str, str | int]]) -> str:
        parts = [f"{column}/{op}/{quote(str(value), safe='')}" for column, op, value in filters]
        return "/".join((table, "/and/".join(parts))) if parts else table

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "plants.search" and isinstance(options, PlantSearch):
            return await self._plants(options)
        if capability_id == "plants.chemicals" and isinstance(options, PlantChemicals):
            return await self._chemicals(options)
        if capability_id == "facilities.search" and isinstance(options, FacilitySearch):
            return await self._facilities(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _fitting(
        self, path: str, options: FacilitySearch | PlantSearch, names: dict[str, str | None]
    ) -> tuple[list[Row], HttpResult, str]:
        """One page of rows whose names fit, one more row when others follow, and a note.

        EPA finds letters only, so B & F MACHINE is asked for as MACHINE and checked here.
        """
        wanted = {column: WantedName(name) for column, name in names.items() if name}
        if not wanted:
            return *await self._rows(f"{path}/{_window(options)}"), ""
        rows, response = await self._rows(f"{path}/1:{_NAME_ROWS}")
        fits = [
            row
            for row in rows
            if all(
                name.rank(_text(row.get(column)) or "") is not None
                for column, name in wanted.items()
            )
        ]
        cut = f" {CANDIDATE_NOTE}" if fits else ""
        if len(rows) >= _NAME_ROWS:
            cut += (
                f" Only the first {_NAME_ROWS:,} records with these letters were read. Add a place."
            )
        return fits[options.offset : options.offset + options.limit + 1], response, cut

    async def _facilities(self, options: FacilitySearch) -> AdapterResult:
        filters: list[tuple[str, str, str | int]] = []
        if options.name:
            filters += _holds("primary_name", options.name)
        if options.state:
            filters.append(("state_code", "equals", options.state.upper()))
        if options.city:
            filters.append(("city_name", "equals", options.city))
        if options.zip_code:
            filters.append(("postal_code", "beginsWith", options.zip_code))
        path = self._path("frs.frs_facility_site", filters)
        rows, response, cut = await self._fitting(
            f"{path}/sort/registry_id:asc", options, {"primary_name": options.name}
        )
        found: list[JsonValue] = []
        items: list[Primitive] = []
        for row in rows[: options.limit]:
            key, name = _text(row.get("registry_id")), _text(row.get("primary_name"))
            if not key or not name:
                continue
            place = " ".join(
                p for k in ("city_name", "state_code", "postal_code") if (p := _text(row.get(k)))
            )
            facts: Row = {
                "name": name,
                "epa_registry_id": key,
                "address": _address(row.get("location_address"), place),
                "name_match": WantedName(options.name).label(name) if options.name else None,
                "county": _text(row.get("county_name")),
                "site_type": _text(row.get("site_type_name")),
                "operating_status": _text(row.get("operating_status")),
                "record_url": f"https://echo.epa.gov/detailed-facility-report?fid={key}",
            }
            found.append(facts)
            items.append(
                _organization(
                    self.provider_id,
                    key,
                    name,
                    facts,
                    {"epa_registry_id": key},
                    str(facts["record_url"]),
                )
            )
        return AdapterResult(
            data={
                "facilities": found,
                "count": len(found),
                "note": "Includes closed sites and sites with one old permit. A record does not "
                f"prove the site is open.{cut}",
            },
            primitives=items,
            source_urls=[response.url],
            page=_more(options, len(rows)),
        )

    async def _plants(self, options: PlantSearch) -> AdapterResult:
        filters: list[tuple[str, str, str | int]] = []
        if options.name:
            filters += _holds("facility_name", options.name)
        if options.parent:
            filters += _holds("standardized_parent_company", options.parent)
        if options.state:
            filters.append(("state_abbr", "equals", options.state.upper()))
        if options.city:
            filters.append(("city_name", "equals", options.city))
        path = self._path("tri.tri_facility", filters)
        # EPA returns rows in no fixed order, so pages would overlap without a sort.
        order = "tri_facility_id"
        year = None
        if options.chemical:
            year = options.year or _latest_tri_year(datetime.now(UTC).date())
            forms = self._path(
                "tri.tri_reporting_form",
                [
                    ("reporting_year", "equals", year),
                    ("cas_chem_name", "contains", options.chemical),
                ],
            )
            path = f"{path}/join/{forms}"
            order = "tri.tri_reporting_form.doc_ctrl_num"
        rows, response, cut = await self._fitting(
            f"{path}/sort/{order}:asc",
            options,
            {"facility_name": options.name, "standardized_parent_company": options.parent},
        )
        plants: dict[str, Row] = {}
        for row in rows[: options.limit]:
            key, name = _text(row.get("tri_facility_id")), _text(row.get("facility_name"))
            if not key or not name:
                continue
            facts = plants.setdefault(key, self._plant(key, name, row))
            for label, asked, found in (
                ("name_match", options.name, name),
                ("parent_match", options.parent, _text(row.get("standardized_parent_company"))),
            ):
                if asked:
                    facts[label] = WantedName(asked).label(found)
            if options.chemical:
                cast("list[JsonValue]", facts.setdefault("chemicals", [])).append(
                    {
                        "chemical": _text(row.get("cas_chem_name")),
                        "year": _whole(row.get("reporting_year")),
                        "most_on_site_pounds": _ON_SITE_POUNDS.get(
                            str(row.get("max_amount_of_chem"))
                        ),
                    }
                )
        return AdapterResult(
            data={
                "plants": cast(JsonValue, list(plants.values())),
                "count": len(plants),
                "reporting_year": year,
                "note": "Covers plants that ever reported to EPA's Toxics Release Inventory, "
                "mostly manufacturers with 10 or more workers. Some have closed or stopped "
                f"reporting. Use plants.chemicals to see the latest report.{cut}",
            },
            primitives=[
                _organization(
                    self.provider_id,
                    key,
                    str(facts["name"]),
                    facts,
                    {"tri_facility_id": key},
                    str(facts["record_url"]),
                )
                for key, facts in plants.items()
            ],
            source_urls=[response.url],
            page=_more(options, len(rows)),
        )

    @staticmethod
    def _plant(key: str, name: str, row: Row) -> Row:
        parent = _text(row.get("standardized_parent_company")) or _text(row.get("parent_co_name"))
        place = " ".join(
            p for k in ("city_name", "state_abbr", "zip_code") if (p := _text(row.get(k)))
        )
        return {
            "name": name,
            "tri_facility_id": key,
            "parent_company": None if parent == "NA" else parent,
            "address": _address(row.get("street_address"), place),
            "county": _text(row.get("county_name")),
            "marked_closed": str(row.get("fac_closed_ind")) == "1",
            "epa_registry_id": _text(row.get("epa_registry_id")),
            "record_url": f"https://enviro.epa.gov/facts/tri/ef-facilities/#/Facility/{quote(key)}",
        }

    async def _chemicals(self, options: PlantChemicals) -> AdapterResult:
        key = options.tri_facility_id.upper()
        year = options.year
        urls: list[str] = []
        years: list[int] = []
        if year is None:
            recent = datetime.now(UTC).year - 10
            everything = [("tri_facility_id", "equals", key)]
            path = self._path(
                "tri.tri_reporting_form",
                [*everything, ("reporting_year", "greaterThanEqual", recent)],
            )
            forms, response = await self._rows(f"{path}/1:5000")
            if not forms:  # The plant may have stopped reporting long ago.
                path = self._path("tri.tri_reporting_form", [*everything])
                forms, response = await self._rows(f"{path}/1:5000")
            urls.append(response.url)
            years = sorted({y for r in forms if (y := _whole(r.get("reporting_year")))})
            if not years:
                return AdapterResult(
                    data={"tri_facility_id": key, "chemicals": [], "count": 0},
                    source_urls=urls,
                )
            year = years[-1]
        wanted = self._path(
            "tri.tri_reporting_form",
            [("tri_facility_id", "equals", key), ("reporting_year", "equals", year)],
        )
        # Short forms have no release rows, so an inner join would hide those chemicals.
        (forms, first), (releases, second) = await asyncio.gather(
            self._rows(f"{wanted}/1:1000"),
            self._rows(f"{wanted}/join/tri.tri_release_qty/1:5000"),
        )
        urls += [first.url, second.url]
        amounts: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for row in releases:
            quantity = _number(row.get("total_release"))
            if quantity is not None:
                form = str(row.get("doc_ctrl_num"))
                amounts[form][_medium(str(row.get("environmental_medium") or ""))] += quantity
        chemicals: list[JsonValue] = []
        for row in forms:
            released = amounts.get(str(row.get("doc_ctrl_num")))
            chemical = _text(row.get("cas_chem_name"))
            unit = "grams" if chemical and "dioxin" in chemical.lower() else "pounds"
            chemicals.append(
                {
                    "chemical": chemical,
                    "unit": unit,
                    "released_on_site": round(sum(released.values()), 2) if released else None,
                    "by_route": (
                        cast(JsonValue, {k: round(v, 2) for k, v in released.items()})
                        if released
                        else None
                    ),
                    "most_on_site_pounds": _ON_SITE_POUNDS.get(str(row.get("max_amount_of_chem"))),
                    "short_form": _text(row.get("form_type_ind")) == "S",
                }
            )
        chemicals.sort(key=lambda c: -(_number(as_object(c).get("released_on_site")) or 0.0))
        name = f"{key} chemicals {year}"
        facts: Row = {
            "tri_facility_id": key,
            "reporting_year": year,
            "chemicals": chemicals,
        }
        return AdapterResult(
            data=facts
            | {
                "count": len(chemicals),
                "years_reported": cast(JsonValue, years) or None,
                "note": "Plants report these figures themselves. Amounts are on-site releases and "
                "leave out waste sent elsewhere. A short form means the plant used a small "
                "amount and gave no quantities.",
            },
            primitives=[
                _organization(
                    self.provider_id, f"{key}:{year}", name, facts, {"tri_facility_id": key}
                )
            ],
            source_urls=urls,
        )


def _latest_tri_year(today: date) -> int:
    # Plants file by July for the year before, and EPA publishes the figures by autumn.
    return today.year - (1 if today.month >= 11 else 2)


def _medium(code: str) -> str:
    if code.startswith("AIR"):
        return "air"
    if code.startswith("WATER"):
        return "water"
    return "underground" if code.startswith("UNINJ") else "land"


def _holds(column: str, name: str) -> list[tuple[str, str, str | int]]:
    return [(column, "contains", stem) for stem in WantedName(name).stems()]


def _window(options: FacilitySearch | PlantSearch) -> str:
    # One extra row shows whether another page exists. EPA does not return a total.
    return f"{options.offset + 1}:{options.offset + options.limit + 1}"


def _more(options: FacilitySearch | PlantSearch, received: int) -> Page | None:
    if received <= options.limit:
        return None
    return Page(next_cursor=str(options.offset + options.limit))


# --- CMS ---------------------------------------------------------------------------------------

_CMS_PAGE = 500
_CARE_HOST = "data.cms.gov"
_PAY_HOST = "openpaymentsdata.cms.gov"
_HOSPITALS = "xubh-q36u"
_NURSING_HOMES = "4pq5-n9py"
# Payments grouped by recipient and kind of payment, one table for each program year.
_PAYMENT_YEARS = {
    2019: "0ff0961f-8295-477c-8044-85b9a0753893",
    2020: "1fd2be47-cb72-435a-b2df-142f38e99a05",
    2021: "d35243be-55cb-5087-931e-a294e0e0917f",
    2022: "686b765e-f4b7-4d35-a050-fb5af926dbbe",
    2023: "4017acfa-0eeb-4b8a-b68c-3b41e779c4a2",
    2024: "88822473-9093-46fc-ad38-81330eb8de4b",
    2025: "c32fc4ae-7aaf-46af-975f-55d6ca4230f1",
}


class _Dkan:
    """CMS runs its public tables on DKAN, whose query API takes numbered conditions."""

    def __init__(self, http: HttpGateway, host: str, base: str, provider: str) -> None:
        self._http, self._host, self._provider = http, host, provider
        self._base = f"https://{host}{base}/api/1/datastore/query"

    async def read(
        self, dataset: str, conditions: list[tuple[str, str, str]], limit: int, offset: int
    ) -> tuple[list[Row], int, str]:
        params: dict[str, str | int | float | bool | None] = {"limit": limit, "offset": offset}
        for index, (column, op, value) in enumerate(conditions):
            params |= {
                f"conditions[{index}][property]": column,
                f"conditions[{index}][operator]": op,
                f"conditions[{index}][value]": value,
            }
        response = await self._http.get(
            f"{self._base}/{dataset}/0", params=params, allowed_hosts=(self._host,)
        )
        ensure_success(response, provider=self._provider)
        payload = as_object(response.json())
        if not isinstance(payload.get("results"), list):
            raise UpstreamError("CMS returned no table")
        rows = [as_object(row) for row in as_list(payload.get("results"))]
        return rows, _whole(payload.get("count")) or len(rows), response.url

    async def read_all(
        self, dataset: str, conditions: list[tuple[str, str, str]], ceiling: int
    ) -> tuple[list[Row], int, str]:
        rows, total, url = await self.read(dataset, conditions, _CMS_PAGE, 0)
        while len(rows) < min(total, ceiling):
            more, _, _ = await self.read(dataset, conditions, _CMS_PAGE, len(rows))
            if not more:
                break
            rows += more
        return rows, total, url


class HospitalRatings(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(default=None, min_length=3, max_length=120)
    state: str | None = Field(default=None, pattern=_STATE)
    city: str | None = Field(default=None, min_length=2, max_length=60)
    min_rating: int | None = Field(default=None, ge=1, le=5)
    max_rating: int | None = Field(default=None, ge=1, le=5)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check_scope(self) -> HospitalRatings:
        if not (self.name or self.state):
            raise ValueError("Give a name or state")
        return self


class NursingHomes(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(default=None, min_length=3, max_length=120)
    chain: str | None = Field(
        default=None, min_length=3, max_length=120, description="Chain name, such as Genesis."
    )
    state: str | None = Field(default=None, pattern=_STATE)
    city: str | None = Field(default=None, min_length=2, max_length=60)
    min_beds: int | None = Field(default=None, ge=1, le=5_000)
    min_rating: int | None = Field(default=None, ge=1, le=5)
    max_rating: int | None = Field(default=None, ge=1, le=5)
    changed_owner: bool | None = Field(
        default=None, description="True for homes that changed owner in the last 12 months."
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=20_000)

    @model_validator(mode="after")
    def check_scope(self) -> NursingHomes:
        if not (self.name or self.chain or self.state):
            raise ValueError("Give a name, chain or state")
        return self


class CareCompareAdapter(SourceAdapter):
    provider_id = "cms-care-compare"

    def __init__(self, http: HttpGateway) -> None:
        self._tables = _Dkan(http, _CARE_HOST, "/provider-data", self.provider_id)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"hospitals.ratings", "nursing-homes.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Care Compare",
            description=(
                "Star ratings, ownership, beds, staffing, fines and chains for US hospitals and "
                "nursing homes."
            ),
            homepage="https://data.cms.gov/provider-data/",
            license="U.S. Government public domain",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
            capabilities=(
                CapabilityDescriptor(
                    id="hospitals.ratings",
                    summary=(
                        "Get a hospital's star rating, type, owner and phone, or list hospitals "
                        "in a state by rating."
                    ),
                    input_model=HospitalRatings,
                ),
                CapabilityDescriptor(
                    id="nursing-homes.search",
                    summary=(
                        "Find nursing homes by state, chain, beds, star rating or a recent change "
                        "of owner, with fines and staff turnover."
                    ),
                    input_model=NursingHomes,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "hospitals.ratings" and isinstance(options, HospitalRatings):
            return await self._run(options, _HOSPITALS, "facility_name", "hospitals")
        if capability_id == "nursing-homes.search" and isinstance(options, NursingHomes):
            return await self._run(options, _NURSING_HOMES, "provider_name", "nursing_homes")
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _run(
        self, options: HospitalRatings | NursingHomes, dataset: str, name: str, label: str
    ) -> AdapterResult:
        conditions: list[tuple[str, str, str]] = []
        if options.state:
            conditions.append(("state", "=", options.state.upper()))
        if options.city:
            conditions.append(("citytown", "=", options.city.upper()))
        if options.name:
            conditions.append((name, "like", f"%{options.name.upper()}%"))
        if isinstance(options, NursingHomes):
            if options.chain:
                conditions.append(("chain_name", "like", f"%{options.chain.upper()}%"))
            if options.changed_owner is not None:
                flag = "Y" if options.changed_owner else "N"
                conditions.append(("provider_changed_ownership_in_last_12_months", "=", flag))
        # CMS stores numbers as text, so it would sort 99 above 100. Compare them here instead.
        rows, _, url = await self._tables.read_all(dataset, conditions, 20_000)
        build = _hospital if dataset == _HOSPITALS else _nursing_home
        found = [facts for row in rows if (facts := build(row)) and _keep(options, facts)]
        size = "beds" if dataset == _NURSING_HOMES else "overall_rating"
        found.sort(key=lambda f: (-(_number(f.get(size)) or 0.0), str(f["name"])))
        page = found[options.offset : options.offset + options.limit]
        end = options.offset + len(page)
        return AdapterResult(
            data={
                label: cast(JsonValue, page),
                "count": len(page),
                "total": len(found),
                "note": "A missing rating means CMS had too little data, not a low score. "
                "Covers places that take Medicare or Medicaid.",
            },
            primitives=[
                _organization(
                    self.provider_id,
                    str(facts["ccn"]),
                    str(facts["name"]),
                    facts,
                    {"ccn": str(facts["ccn"])},
                    str(facts["record_url"]),
                )
                for facts in page
            ],
            source_urls=[url],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
        )


def _keep(options: HospitalRatings | NursingHomes, facts: Row) -> bool:
    rating = _whole(facts.get("overall_rating"))
    if options.min_rating is not None and (rating is None or rating < options.min_rating):
        return False
    if options.max_rating is not None and (rating is None or rating > options.max_rating):
        return False
    if isinstance(options, NursingHomes) and options.min_beds is not None:
        return (_whole(facts.get("beds")) or 0) >= options.min_beds
    return True


def _hospital(row: Row) -> Row | None:
    ccn, name = _text(row.get("facility_id")), _text(row.get("facility_name"))
    if not ccn or not name:
        return None
    place = " ".join(p for k in ("citytown", "state", "zip_code") if (p := _text(row.get(k))))
    return {
        "name": name,
        "ccn": ccn,
        "overall_rating": _whole(row.get("hospital_overall_rating")),
        "hospital_type": _text(row.get("hospital_type")),
        "ownership": _text(row.get("hospital_ownership")),
        "emergency_services": row.get("emergency_services") == "Yes",
        "address": _address(row.get("address"), place),
        "county": _text(row.get("countyparish")),
        "phone": _text(row.get("telephone_number")),
        "safety_measures_worse": _whole(row.get("count_of_safety_measures_worse")),
        "readmission_measures_worse": _whole(row.get("count_of_readm_measures_worse")),
        "mortality_measures_worse": _whole(row.get("count_of_mort_measures_worse")),
        "record_url": f"https://www.medicare.gov/care-compare/details/hospital/{quote(ccn)}",
    }


def _nursing_home(row: Row) -> Row | None:
    ccn = _text(row.get("cms_certification_number_ccn"))
    name = _text(row.get("provider_name"))
    if not ccn or not name:
        return None
    place = " ".join(p for k in ("citytown", "state", "zip_code") if (p := _text(row.get(k))))
    return {
        "name": name,
        "ccn": ccn,
        "legal_name": _text(row.get("legal_business_name")),
        "chain": _text(row.get("chain_name")),
        "homes_in_chain": _whole(row.get("number_of_facilities_in_chain")),
        "beds": _whole(row.get("number_of_certified_beds")),
        "residents_per_day": _number(row.get("average_number_of_residents_per_day")),
        "overall_rating": _whole(row.get("overall_rating")),
        "staffing_rating": _whole(row.get("staffing_rating")),
        "nursing_staff_turnover_percent": _number(row.get("total_nursing_staff_turnover")),
        "ownership": _text(row.get("ownership_type")),
        "changed_owner_last_12_months": (
            row.get("provider_changed_ownership_in_last_12_months") == "Y"
        ),
        "fines": _whole(row.get("number_of_fines")),
        "fines_usd": _number(row.get("total_amount_of_fines_in_dollars")),
        "address": _address(row.get("provider_address"), place),
        "phone": _text(row.get("telephone_number")),
        "data_date": _text(row.get("processing_date")),
        "record_url": f"https://www.medicare.gov/care-compare/details/nursing-home/{quote(ccn)}",
    }


class PaymentSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    npi: str | None = Field(
        default=None, pattern=r"^\d{10}$", description="Best choice. Find it with npi."
    )
    first_name: str | None = Field(default=None, min_length=1, max_length=60)
    last_name: str | None = Field(default=None, min_length=2, max_length=60)
    year: Literal[2019, 2020, 2021, 2022, 2023, 2024, 2025] | None = Field(
        default=None, description="Program year. Leave out for every year since 2019."
    )

    @model_validator(mode="after")
    def check_person(self) -> PaymentSearch:
        if not self.npi and not (self.first_name and self.last_name):
            raise ValueError("Give an npi, or a first and last name")
        return self


class OpenPaymentsAdapter(SourceAdapter):
    provider_id = "cms-open-payments"

    def __init__(self, http: HttpGateway) -> None:
        self._tables = _Dkan(http, _PAY_HOST, "", self.provider_id)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"payments.by_clinician"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Open Payments",
            description="What drug and medical device companies paid US clinicians each year.",
            homepage="https://openpaymentsdata.cms.gov/",
            license="U.S. Government public domain",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
            capabilities=(
                CapabilityDescriptor(
                    id="payments.by_clinician",
                    summary=(
                        "Total the payments a doctor received from drug and device companies, by "
                        "year."
                    ),
                    input_model=PaymentSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "payments.by_clinician" or not isinstance(options, PaymentSearch):
            raise UpstreamError("Expected payments.by_clinician")
        conditions = (
            [("covered_recipient_npi", "=", options.npi)]
            if options.npi
            else [
                ("covered_recipient_profile_last_name", "=", str(options.last_name).upper()),
                ("covered_recipient_profile_first_name", "=", str(options.first_name).upper()),
            ]
        )
        years = [options.year] if options.year else sorted(_PAYMENT_YEARS, reverse=True)
        read = await asyncio.gather(
            *(self._tables.read_all(_PAYMENT_YEARS[y], conditions, 5_000) for y in years)
        )
        people: dict[str, Row] = {}
        totals: dict[str, dict[int, list[float]]] = defaultdict(dict)
        for year, (rows, _, _) in zip(years, read, strict=True):
            for row in rows:
                npi = _text(row.get("covered_recipient_npi")) or f"id-{row.get('recipient_id')}"
                names = [
                    _text(row.get(f"covered_recipient_profile_{part}_name"))
                    for part in ("first", "middle", "last")
                ]
                people.setdefault(npi, {"name": " ".join(n for n in names if n), "npi": npi})
                sums = totals[npi].setdefault(year, [0.0, 0.0])
                sums[0] += _number(row.get("total_amount")) or 0.0
                sums[1] += _number(row.get("number_of_transaction")) or 0.0
        found: list[JsonValue] = [
            person
            | {
                "total_usd": round(sum(v[0] for v in totals[npi].values()), 2),
                "years": [
                    {"year": y, "paid_usd": round(v[0], 2), "payments": int(v[1])}
                    for y, v in sorted(totals[npi].items(), reverse=True)
                ],
            }
            for npi, person in people.items()
        ]
        return AdapterResult(
            data={
                "clinicians": found,
                "count": len(found),
                "years_searched": cast(JsonValue, years),
                "note": "General payments such as meals, travel, fees and royalties. Research "
                "grants are published separately. Several people can share a name, so confirm "
                "the NPI. A payment does not suggest wrongdoing.",
            },
            source_urls=[url for _, _, url in read],
        )


# --- FAA ---------------------------------------------------------------------------------------

_FAA_PAGE = (
    "https://www.faa.gov/licenses_certificates/aircraft_certification/aircraft_registry/"
    "releasable_aircraft_download"
)
AircraftClass = Literal["jet", "turboprop", "helicopter", "piston"]


class AircraftSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    owner: str | None = Field(default=None, min_length=2, max_length=50)
    state: str | None = Field(default=None, pattern=_STATE)
    city: str | None = Field(default=None, min_length=2, max_length=40)
    aircraft_class: AircraftClass | None = None
    make: str | None = Field(default=None, min_length=2, max_length=30)
    model: str | None = Field(default=None, min_length=1, max_length=20)
    registered_since: date | None = Field(
        default=None, description="Only registrations issued on or after this date."
    )
    built_since: int | None = Field(default=None, ge=1900, le=2100)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check_scope(self) -> AircraftSearch:
        if not any(v for k, v in self if k not in {"limit", "offset"}):
            raise ValueError("Give at least one filter")
        return self

    def filters(self) -> list[Filter]:
        out: list[Filter] = []

        def add(column: str, op: str, value: str | int) -> None:
            out.append(Filter.model_validate({"column": column, "op": op, "value": value}))

        for word in (self.owner or "").split():
            add("owner", "contains", word)
        if self.state:
            add("state", "eq", self.state.upper())
        if self.city:
            add("city", "eq", self.city.upper())
        if self.aircraft_class:
            add("aircraft_class", "eq", self.aircraft_class)
        if self.make:
            add("make", "contains", self.make)
        if self.model:
            add("model", "contains", self.model)
        if self.registered_since:
            add("registered", "gte", self.registered_since.isoformat())
        if self.built_since:
            add("year_built", "gte", self.built_since)
        return out


class OwnerSearch(AircraftSearch):
    min_aircraft: int = Field(default=2, ge=1, le=10_000)


class FaaAircraftAdapter(SourceAdapter):
    provider_id = "faa-aircraft"

    def __init__(self, settings: Settings) -> None:
        self._store = settings.lakehouse_dir
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"aircraft.search", "owners.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FAA Aircraft Register",
            description=(
                "Aircraft registered to US companies, by owner, state, class, make and "
                "registration date. Needs a one-time import of a free FAA file."
            ),
            homepage=_FAA_PAGE,
            license="U.S. Government public domain",
            attribution="Federal Aviation Administration (FAA)",
            capabilities=(
                CapabilityDescriptor(
                    id="owners.search",
                    summary=(
                        "Find companies by how many aircraft, jets or helicopters are registered "
                        "to them."
                    ),
                    input_model=OwnerSearch,
                ),
                CapabilityDescriptor(
                    id="aircraft.search",
                    summary=(
                        "List aircraft registered to a company, or new jet registrations, with "
                        "make, model, year and tail number."
                    ),
                    input_model=AircraftSearch,
                ),
            ),
        )

    def check_configuration(self) -> None:
        self._local()

    def _local(self) -> Path:
        local = self._store / FAA_AIRCRAFT_PARQUET if self._store else None
        if not local or not local.is_file():
            raise ProviderNotConfigured(
                "Import the FAA register once. Download ReleasableAircraft.zip from "
                f"{_FAA_PAGE} in a browser, set PERGAMON_LAKEHOUSE_DIR, then run: "
                'uvx --from "pergamon[lakehouse] @ git+https://github.com/MarkLernReBar/pergamon" '
                "pergamon lakehouse import faa-aircraft --file ReleasableAircraft.zip"
            )
        return local

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        local = self._local()
        if not isinstance(options, AircraftSearch):
            raise UpstreamError("Expected an aircraft search")
        condition, bound = duckdb_where(options.filters())
        where = condition or "true"
        if capability_id == "owners.search" and isinstance(options, OwnerSearch):
            rows, total = await asyncio.to_thread(
                query_faa_owners,
                local,
                where,
                bound,
                options.min_aircraft,
                options.limit,
                options.offset,
            )
            label = "owners"
        elif capability_id == "aircraft.search":
            rows, total = await asyncio.to_thread(
                query_faa_aircraft, local, where, bound, options.limit, options.offset
            )
            label = "aircraft"
        else:
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        items: list[Primitive] = []
        for row in rows:
            owner = str(row["owner"])
            tail = _text(row.get("tail_number"))
            url = None
            if tail:
                url = f"https://registry.faa.gov/AircraftInquiry/Search/NNumberResult?nNumberTxt={tail}"
                row["record_url"] = url
            items.append(
                _organization(
                    self.provider_id,
                    tail or f"{owner}:{row.get('city')}:{row.get('state')}",
                    owner,
                    row,
                    {"tail_number": tail} if tail else {},
                    url,
                )
            )
        end = options.offset + len(rows)
        imported = note_local_copy(local)
        return AdapterResult(
            data={
                label: cast(JsonValue, rows),
                "count": len(rows),
                "total": total,
                "local_copy_imported": imported,
                "note": "The registered owner is often a bank, trust or leasing company, not the "
                "operator. Many companies split aircraft across LLCs. Aircraft registered to "
                "individuals are left out.",
            },
            primitives=items,
            source_urls=[_FAA_PAGE],
            page=Page(total=total, next_cursor=str(end) if end < total else None),
        )


# --- SAM.gov -----------------------------------------------------------------------------------

_SAM_HOST = "api.sam.gov"
_SAM_KEY_HELP = "https://open.gsa.gov/api/entity-api/"
_SET_ASIDES = {
    "small_business": "SBA",
    "8a": "8A",
    "hubzone": "HZC",
    "service_disabled_veteran": "SDVOSBC",
    "women_owned": "WOSB",
}
SetAside = Literal["small_business", "8a", "hubzone", "service_disabled_veteran", "women_owned"]


class BidSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    title: str | None = Field(default=None, min_length=2, max_length=120)
    naics: str | None = Field(default=None, pattern=r"^\d{2,6}$", description="Industry code.")
    state: str | None = Field(
        default=None, pattern=_STATE, description="State where the work is done."
    )
    set_aside: SetAside | None = None
    due_within_days: int = Field(
        default=90, ge=1, le=360, description="Only bids whose deadline falls in this window."
    )
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=1_000)


class ContractorSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    uei: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{12}$")
    state: str | None = Field(default=None, pattern=_STATE)
    primary_naics: str | None = Field(default=None, pattern=r"^\d{6}$")
    page: int = Field(default=0, ge=0, le=999, description="SAM.gov returns 10 records a page.")

    @model_validator(mode="after")
    def check_scope(self) -> ContractorSearch:
        if not any((self.name, self.uei, self.primary_naics)):
            raise ValueError("Give a name, uei or primary_naics")
        return self


def _sam_rows(payload: Row, key: str, before: int) -> tuple[int, list[JsonValue]]:
    """SAM.gov states its total. No total, or a total with no rows, is not an empty answer."""
    total, rows = _whole(payload.get("totalRecords")), _list(payload.get(key))
    if total is None or (not rows and before < total):
        raise UpstreamError(
            "SAM.gov sent an answer that could not be read, so it is not evidence that nothing "
            "matches"
        )
    return total, rows


class SamGovAdapter(SourceAdapter):
    provider_id = "sam-gov"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._key = settings.sam_api_key
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"opportunities.search", "contractors.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SAM.gov",
            description=(
                "US federal bids that are still open, and companies registered to sell to the "
                "government with their small business certifications. Needs a free key."
            ),
            homepage="https://sam.gov",
            license="U.S. Government public data",
            attribution="U.S. General Services Administration (SAM.gov)",
            capabilities=(
                CapabilityDescriptor(
                    id="opportunities.search",
                    summary=(
                        "Find open US federal bids by keyword, industry code, state, set-aside "
                        "and deadline, with the buyer's contact."
                    ),
                    input_model=BidSearch,
                ),
                CapabilityDescriptor(
                    id="contractors.search",
                    summary=(
                        "Find companies registered to sell to the US government, with small "
                        "business certifications and industry codes."
                    ),
                    input_model=ContractorSearch,
                ),
            ),
        )

    def check_configuration(self) -> None:
        self._configured_key()

    def _configured_key(self) -> str:
        if not self._key:
            raise ProviderNotConfigured(
                "SAM.gov needs a free key. Sign in at sam.gov, open Account Details, copy the "
                "Public API Key and set it in PERGAMON_SAM_API_KEY"
            )
        return self._key

    async def _read(self, path: str, params: dict[str, str | int]) -> tuple[Row, str]:
        key = self._configured_key()
        response = await self._http.get(
            f"https://{_SAM_HOST}/{path}",
            params=params,
            # A header keeps the key out of saved URLs and logs.
            headers={"X-Api-Key": key},
            allowed_hosts=(_SAM_HOST,),
        )
        try:
            ensure_success(response, provider=self.provider_id)
        except UpstreamRateLimited as exc:
            raise UpstreamRateLimited(
                "SAM.gov has no requests left for this key today. A personal key without a "
                "SAM.gov role gets 10 a day, and one with a role gets 1,000",
                upstream_status=429,
            ) from exc
        except UpstreamRejected as exc:
            if exc.upstream_status in {401, 403}:
                raise InvalidOptions(
                    f"SAM.gov answered HTTP {exc.upstream_status} and may have refused the key. "
                    "Keys expire, so copy a new one from Account Details into PERGAMON_SAM_API_KEY",
                    details={"help": _SAM_KEY_HELP},
                ) from exc
            raise
        return as_object(response.json()), response.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "opportunities.search" and isinstance(options, BidSearch):
            return await self._bids(options)
        if capability_id == "contractors.search" and isinstance(options, ContractorSearch):
            return await self._contractors(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _bids(self, options: BidSearch) -> AdapterResult:
        today = datetime.now(UTC).date()

        def day(value: date) -> str:
            return value.strftime("%m/%d/%Y")

        params: dict[str, str | int] = {
            # SAM.gov allows one year between the two posted dates.
            "postedFrom": day(today - timedelta(days=364)),
            "postedTo": day(today),
            "rdlfrom": day(today),
            "rdlto": day(today + timedelta(days=options.due_within_days)),
            "limit": options.limit,
            "offset": options.page,
        }
        if options.title:
            params["title"] = options.title
        if options.naics:
            params["ncode"] = options.naics
        if options.state:
            params["state"] = options.state.upper()
        if options.set_aside:
            params["typeOfSetAside"] = _SET_ASIDES[options.set_aside]
        payload, url = await self._read("opportunities/v2/search", params)
        total, rows = _sam_rows(payload, "opportunitiesData", options.page * options.limit)
        bids: list[JsonValue] = []
        items: list[Primitive] = []
        for raw in rows:
            row = _object(raw)
            key, title = _text(row.get("noticeId")), _text(row.get("title"))
            if not key or not title or row.get("type") == "Award Notice":
                continue
            place = _object(row.get("placeOfPerformance"))
            facts: Row = {
                "title": title,
                "notice_id": key,
                "solicitation_number": _text(row.get("solicitationNumber")),
                "agency": _text(row.get("fullParentPathName")),
                "notice_type": _text(row.get("type")),
                "posted": _text(row.get("postedDate")),
                "deadline": _text(row.get("responseDeadLine")),
                "set_aside": _text(row.get("typeOfSetAsideDescription")),
                "naics": _text(row.get("naicsCode")),
                "place_of_performance": _address(
                    _object(place.get("city")).get("name"),
                    _object(place.get("state")).get("code"),
                ),
                "contacts": [
                    {
                        "name": _text(person.get("fullName")),
                        "email": _text(person.get("email")),
                        "phone": _text(person.get("phone")),
                    }
                    for contact in _list(row.get("pointOfContact"))
                    if (person := _object(contact))
                ],
                "record_url": _text(row.get("uiLink")) or f"https://sam.gov/opp/{quote(key)}/view",
            }
            bids.append(facts)
            items.append(
                Event(
                    id=f"{self.provider_id}:{key}",
                    provider=self.provider_id,
                    title=title[:300],
                    name=title[:300],
                    organizer=_text(row.get("fullParentPathName")),
                    url=str(facts["record_url"]),
                    identifiers={"notice_id": key},
                    attributes=facts,
                )
            )
        shown = (options.page + 1) * options.limit
        return AdapterResult(
            data={
                "bids": bids,
                "count": len(bids),
                "total": total,
                "note": "Deadlines can move and notices can be cancelled. Check the notice before "
                "acting. Notices posted over a year ago are left out.",
            },
            primitives=items,
            source_urls=[url],
            page=Page(total=total, next_cursor=str(options.page + 1) if shown < total else None),
        )

    async def _contractors(self, options: ContractorSearch) -> AdapterResult:
        params: dict[str, str | int] = {
            "registrationStatus": "A",
            "includeSections": "entityRegistration,coreData,assertions",
            "page": options.page,
        }
        if options.name:
            params["legalBusinessName"] = options.name
        if options.uei:
            params["ueiSAM"] = options.uei.upper()
        if options.state:
            params["physicalAddressProvinceOrStateCode"] = options.state.upper()
        if options.primary_naics:
            params["primaryNaics"] = options.primary_naics
        payload, url = await self._read("entity-information/v3/entities", params)
        total, rows = _sam_rows(payload, "entityData", options.page * 10)
        found: list[JsonValue] = []
        items: list[Primitive] = []
        for raw in rows:
            row = _object(raw)
            facts = _contractor(row)
            if facts is None:
                continue
            found.append(facts)
            uei = str(facts["uei"])
            items.append(
                _organization(
                    self.provider_id,
                    uei,
                    str(facts["name"]),
                    facts,
                    {"uei": uei},
                    str(facts["record_url"]),
                )
            )
        shown = (options.page + 1) * 10
        return AdapterResult(
            data={
                "contractors": found,
                "count": len(found),
                "total": total,
                "note": "Business types are the company's own claims. sba_certifications come from "
                "the SBA. Registration does not prove the company has won a contract.",
            },
            primitives=items,
            source_urls=[url],
            page=Page(total=total, next_cursor=str(options.page + 1) if shown < total else None),
        )


def _contractor(row: Row) -> Row | None:
    registration = _object(row.get("entityRegistration"))
    uei, name = _text(registration.get("ueiSAM")), _text(registration.get("legalBusinessName"))
    if not uei or not name:
        return None
    core = _object(row.get("coreData"))
    address = _object(core.get("physicalAddress"))
    types = _object(core.get("businessTypes"))
    goods = _object(_object(row.get("assertions")).get("goodsAndServices"))
    place = " ".join(
        p for k in ("city", "stateOrProvinceCode", "zipCode") if (p := _text(address.get(k)))
    )
    return {
        "name": name,
        "dba_name": _text(registration.get("dbaName")),
        "uei": uei,
        "cage_code": _text(registration.get("cageCode")),
        "registered": _text(registration.get("registrationDate")),
        "registration_expires": _text(registration.get("registrationExpirationDate")),
        "excluded_from_contracts": registration.get("exclusionStatusFlag") == "Y",
        **site_fields(
            _object(core.get("entityInformation")).get("entityURL"),
            name,
            registration.get("dbaName"),
            add_scheme=False,
        ),
        "address": _address(address.get("addressLine1"), place),
        "primary_naics": _text(goods.get("primaryNaics")),
        "business_types": [
            label
            for item in _list(types.get("businessTypeList"))
            if (label := _text(_object(item).get("businessTypeDesc")))
        ],
        "sba_certifications": [
            {
                "certification": label,
                "since": _text(_object(item).get("certificationEntryDate")),
                "until": _text(_object(item).get("certificationExitDate")),
            }
            for item in _list(types.get("sbaBusinessTypeList"))
            if (label := _text(_object(item).get("sbaBusinessTypeDesc")))
        ],
        "record_url": f"https://sam.gov/entity/{quote(uei)}/coreData",
    }


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [
        EpaPlantsAdapter(http),
        CareCompareAdapter(http),
        OpenPaymentsAdapter(http),
        FaaAircraftAdapter(settings),
        SamGovAdapter(settings, http),
    ]
