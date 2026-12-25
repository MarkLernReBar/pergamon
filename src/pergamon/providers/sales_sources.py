"""Company facts for sales research that need a search across a whole public register.

- ``fmcsa-fleets``: find US companies by the trucks and drivers they report to FMCSA.
- ``open-data-finder``: find which registered city, county or state table holds a fact.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, date, datetime
from itertools import zip_longest
from typing import Literal, cast

import httpx
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Dataset, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.lakehouse import FMCSA_FLEETS_PARQUET, query_fmcsa_fleets
from pergamon.providers.portals import publishers
from pergamon.providers.table_query import (
    Filter,
    Scalar,
    duckdb_where,
    soda3_body,
    soql_order,
    soql_where,
)
from pergamon.providers.utils import as_list, as_object, optional_int

# The register has millions of rows and version 3 can take minutes on a new question.
_FLEET_TIMEOUT_SECONDS = 240.0
_KEEP_FINISHED_SECONDS = 900.0
_MAX_RUNNING = 6
_TOKEN_HELP = "https://dev.socrata.com/docs/app-tokens"

# Readable cargo names for the register's flag columns.
_CARGO = {
    "general_freight": "crgo_genfreight",
    "household_goods": "crgo_household",
    "metal": "crgo_metalsheet",
    "motor_vehicles": "crgo_motoveh",
    "logs_lumber": "crgo_logpole",
    "building_materials": "crgo_bldgmat",
    "machinery": "crgo_machlrg",
    "fresh_produce": "crgo_produce",
    "liquids_gases": "crgo_liqgas",
    "intermodal_containers": "crgo_intermodal",
    "passengers": "crgo_passengers",
    "oilfield_equipment": "crgo_oilfield",
    "livestock": "crgo_livestock",
    "grain_feed_hay": "crgo_grainfeed",
    "coal": "crgo_coalcoke",
    "meat": "crgo_meat",
    "garbage": "crgo_garbage",
    "us_mail": "crgo_usmail",
    "chemicals": "crgo_chem",
    "dry_bulk": "crgo_drybulk",
    "refrigerated_food": "crgo_coldfood",
    "beverages": "crgo_beverages",
    "paper": "crgo_paperprod",
    "utilities": "crgo_utility",
    "farm_supplies": "crgo_farmsupp",
    "construction": "crgo_construct",
    "water_well": "crgo_waterwell",
}
Cargo = Literal[
    "general_freight",
    "household_goods",
    "metal",
    "motor_vehicles",
    "logs_lumber",
    "building_materials",
    "machinery",
    "fresh_produce",
    "liquids_gases",
    "intermodal_containers",
    "passengers",
    "oilfield_equipment",
    "livestock",
    "grain_feed_hay",
    "coal",
    "meat",
    "garbage",
    "us_mail",
    "chemicals",
    "dry_bulk",
    "refrigerated_food",
    "beverages",
    "paper",
    "utilities",
    "farm_supplies",
    "construction",
    "water_well",
]


class CarrierSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the legal or DBA name, such as plumbing or a company name. Parts of words "
            "match too, so roofing also finds waterproofing."
        ),
    )
    dba_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the doing-business-as (DBA) name.",
    )
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    city: str | None = Field(default=None, min_length=2, max_length=80)
    zip_prefix: str | None = Field(default=None, pattern=r"^\d{3,5}$")
    min_trucks: int | None = Field(default=None, ge=0, le=1_000_000)
    max_trucks: int | None = Field(default=None, ge=0, le=1_000_000)
    min_drivers: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="Set this with min_trucks to skip companies that mistyped their truck count.",
    )
    cargo: Cargo | None = Field(default=None, description="Freight the company says it hauls.")
    hazmat: bool | None = None
    registered_since: date | None = Field(
        default=None, description="Only companies added to the register on or after this date."
    )
    updated_since: date | None = Field(
        default=None, description="Only fleet counts the company filed on or after this date."
    )
    active_only: bool = True
    include_total: bool = Field(
        default=False,
        description=(
            "Count every matching row on live queries. Runs an extra count(*) query over the "
            "4.4M-row register, which is significantly slower."
        ),
    )
    sort_by_trucks: bool = Field(
        default=False,
        description=(
            "Order live results by power_units descending. Slower over the 4.4M-row register "
            "than returning matches in natural order."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check_scope(self) -> CarrierSearch:
        if not any(
            (self.name, self.dba_name, self.state, self.city, self.zip_prefix, self.min_trucks)
        ):
            raise ValueError(
                "Narrow the search with a name, dba_name, state, city, ZIP or min_trucks"
            )
        if (
            self.min_trucks is not None
            and self.max_trucks is not None
            and self.min_trucks > self.max_trucks
        ):
            raise ValueError("min_trucks is larger than max_trucks")
        return self

    def filters(self) -> list[Filter]:
        out: list[Filter] = []

        def add(column: str, op: str, value: str | int) -> None:
            out.append(Filter.model_validate({"column": column, "op": op, "value": value}))

        if self.active_only:
            add("status_code", "eq", "A")
        if self.state:
            add("phy_state", "eq", self.state.upper())
        if self.city:
            add("phy_city", "eq", self.city.upper())
        if self.zip_prefix:
            add("phy_zip", "starts_with", self.zip_prefix)
        for word in (self.dba_name or "").split():
            add("dba_name", "contains", word)
        if self.min_trucks is not None:
            add("power_units", "gte", self.min_trucks)
        if self.max_trucks is not None:
            add("power_units", "lte", self.max_trucks)
        if self.min_drivers is not None:
            add("total_drivers", "gte", self.min_drivers)
        if self.cargo:
            add(_CARGO[self.cargo], "eq", "X")
        if self.hazmat is not None:
            add("hm_ind", "eq", "Y" if self.hazmat else "N")
        # The register stores dates as YYYYMMDD text, which sorts in date order.
        if self.registered_since:
            add("add_date", "gte", self.registered_since.strftime("%Y%m%d"))
        if self.updated_since:
            add("mcs150_date", "gte", self.updated_since.strftime("%Y%m%d"))
        return out

    def build_soql_where(self) -> str:
        parts: list[str] = []
        base = soql_where(self.filters())
        if base:
            parts.append(base)
        for word in (self.name or "").split():
            lit = "'" + word.replace("'", "''") + "'"
            parts.append(
                f"(contains(upper(`legal_name`),upper({lit})) "
                f"OR contains(upper(`dba_name`),upper({lit})))"
            )
        return " AND ".join(parts)

    def build_duckdb_where(self) -> tuple[str, list[Scalar]]:
        condition, bound = duckdb_where(self.filters())
        parts = [condition] if condition else []
        for word in (self.name or "").split():
            parts.append(
                '(contains(upper("legal_name"), upper(?)) '
                'OR contains(upper("dba_name"), upper(?)))'
            )
            bound.extend([word, word])
        return " AND ".join(parts), bound


def _day(value: JsonValue) -> str | None:
    match = re.match(r"(\d{4})(\d{2})(\d{2})", value) if isinstance(value, str) else None
    return "-".join(match.groups()) if match else None


def _count(value: JsonValue) -> int | None:
    return int(value) if isinstance(value, str) and value.isdigit() else optional_int(value)


def _count_warning(trucks: int | None, drivers: int | None) -> str | None:
    """Flag counts such as 100,001 trucks and 4 drivers, which small companies do file."""
    if trucks is None or drivers is None or trucks < 30 or trucks <= 10 * max(drivers, 1):
        return None
    return (
        f"{trucks:,} trucks for {drivers:,} drivers. Likely a filing error, unless the company "
        "rents out vehicles. Do not quote the count without checking"
    )


def _object(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _word(value: JsonValue) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


class FmcsaCensusAdapter(SourceAdapter):
    provider_id = "fmcsa-fleets"
    host = "data.transportation.gov"
    dataset = "az4n-8mr2"
    # Keep email_address strictly excluded from FMCSA projections.
    _FIELDS = (
        "dot_number,legal_name,dba_name,phy_street,phy_city,phy_state,phy_zip,phone,"
        "truck_units,power_units,bus_units,total_drivers,total_cdl,classdef,hm_ind,"
        "business_org_desc,safety_rating,add_date,mcs150_date,mcs150_mileage,"
        "mcs150_mileage_year,status_code,company_officer_1,company_officer_2"
    )

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._store = settings.lakehouse_dir
        self._wait = settings.slow_search_wait_seconds
        self._searches: dict[str, tuple[float, asyncio.Task[AdapterResult]]] = {}
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"carriers.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FMCSA Fleet Register",
            description=(
                "Find US companies by truck and driver counts, state, city, cargo and "
                "registration date. Covers haulers and businesses that run their own trucks."
            ),
            homepage=f"https://{self.host}/d/{self.dataset}",
            license="U.S. Government public data; fleet counts are reported by each company",
            attribution="Federal Motor Carrier Safety Administration (FMCSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="carriers.search",
                    summary=(
                        "Find companies by how many trucks and drivers they have, with a total "
                        "count, address and phone."
                    ),
                    input_model=CarrierSearch,
                ),
            ),
        )

    async def _read(self, params: dict[str, str | int]) -> HttpResult:
        # The register refuses the older address even with a token.
        if self._token:
            try:
                response = await self._http.post_json(
                    f"https://{self.host}/api/v3/views/{self.dataset}/query.json",
                    json_body=soda3_body(params),
                    headers={"X-App-Token": self._token},
                    allowed_hosts=(self.host,),
                    timeout_seconds=_FLEET_TIMEOUT_SECONDS,
                )
            except UpstreamError as exc:
                if not isinstance(exc.__cause__, httpx.TimeoutException):
                    raise
                raise UpstreamError(
                    f"FMCSA did not answer within {_FLEET_TIMEOUT_SECONDS:.0f} seconds. Its "
                    "register is large. Import the file once with pergamon lakehouse for fast "
                    "searches, or look up one company with fmcsa-safer:carriers.get"
                ) from exc
        else:
            response = await self._http.get(
                f"https://{self.host}/resource/{self.dataset}.json",
                params=params,
                allowed_hosts=(self.host,),
            )
        try:
            ensure_success(response, provider=self.provider_id)
        except UpstreamRateLimited as exc:
            if self._token:
                raise UpstreamRateLimited(
                    "FMCSA accepted no more requests with your app token. Wait, or look up one "
                    "company with fmcsa-safer:carriers.get",
                    upstream_status=429,
                ) from exc
            raise UpstreamRateLimited(
                "FMCSA's data portal is limiting anonymous requests. Set a free Socrata app "
                "token in PERGAMON_SOCRATA_APP_TOKEN, import the file once with pergamon "
                "lakehouse, or look up one company with fmcsa-safer:carriers.get",
                upstream_status=429,
                details={
                    "free_token_help": _TOKEN_HELP,
                    "file": f"https://{self.host}/d/{self.dataset}",
                    "import": "pergamon lakehouse import fmcsa-fleets --file FILE.csv --store DIR",
                    "one_company": "fmcsa-safer:carriers.get",
                },
            ) from exc
        except UpstreamRejected as exc:
            reason = " ".join(response.text.split())[:300]
            raise UpstreamRejected(
                f"{exc.message}: {reason}", upstream_status=exc.upstream_status
            ) from exc
        return response

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "carriers.search" or not isinstance(options, CarrierSearch):
            raise UpstreamError("Expected carriers.search")
        local = self._store / FMCSA_FLEETS_PARQUET if self._store else None
        if local and local.is_file():
            condition, bound = options.build_duckdb_where()
            rows, matched = await asyncio.to_thread(
                query_fmcsa_fleets, local, condition or "true", bound, options.limit, options.offset
            )
            copied = datetime.fromtimestamp(local.stat().st_mtime, UTC).date().isoformat()
            return self._result(
                options, cast(JsonValue, rows), matched, [self.descriptor.homepage], copied
            )
        if self._wait is None or not self._token:
            return await self._live(options)
        return await self._patiently(options, self._wait)

    async def _patiently(self, options: CarrierSearch, wait: float) -> AdapterResult:
        """Hand back a slow search when it finishes, even if the first caller had to leave."""
        now = time.monotonic()
        for old, (started, held) in list(self._searches.items()):
            if held.done() and now - started > _KEEP_FINISHED_SECONDS:
                del self._searches[old]
        key = options.model_dump_json()
        if key not in self._searches:
            if sum(not held.done() for _, held in self._searches.values()) >= _MAX_RUNNING:
                raise UpstreamError(
                    "Several fleet searches are still running. Collect one of those first",
                    headers={"Retry-After": "30"},
                )
            self._searches[key] = (now, asyncio.create_task(self._live(options)))
        task = self._searches[key][1]
        done, _ = await asyncio.wait({task}, timeout=wait)
        if not done:
            raise UpstreamError(
                "FMCSA is still working on this search. It is running in the background. Call "
                "again with exactly the same options in 30 seconds to collect the answer",
                headers={"Retry-After": "30"},
            )
        self._searches.pop(key, None)
        return task.result()

    async def _live(self, options: CarrierSearch) -> AdapterResult:
        where = options.build_soql_where()
        query_params: dict[str, str | int] = {
            "$select": self._FIELDS,
            "$where": where,
            "$limit": options.limit,
            "$offset": options.offset,
        }
        if options.sort_by_trucks:
            query_params["$order"] = soql_order("power_units", True, True) + ",dot_number"
        if options.include_total:
            response, counted = await asyncio.gather(
                self._read(query_params),
                self._read({"$select": "count(*) as total", "$where": where}),
            )
            totals = counted.json()
            first = totals[0] if isinstance(totals, list) and totals else None
            total = _count(_object(first).get("total"))
        else:
            response = await self._read(query_params)
            total = None
        return self._result(options, response.json(), total, [self.descriptor.homepage], None)

    def _result(
        self,
        options: CarrierSearch,
        rows: JsonValue,
        total: int | None,
        urls: list[str],
        copied: str | None,
    ) -> AdapterResult:
        carriers: list[JsonValue] = []
        doubtful = 0
        items: list[Primitive] = []
        if not isinstance(rows, list) or (not rows and options.offset < (total or 0)):
            raise UpstreamError(
                "The FMCSA register answer could not be read, so it is not evidence that no "
                "company matches"
            )
        for raw in rows:
            row = _object(raw)
            dot = str(row.get("dot_number") or "")
            name = _word(row.get("legal_name"))
            if not dot or not name:
                continue
            place = " ".join(
                p for k in ("phy_city", "phy_state", "phy_zip") if (p := _word(row.get(k)))
            )
            address = ", ".join(p for p in (_word(row.get("phy_street")), place) if p) or None
            trucks = _count(row.get("power_units"))
            drivers = _count(row.get("total_drivers"))
            warning = _count_warning(trucks, drivers)
            doubtful += warning is not None
            facts: dict[str, JsonValue] = {
                "legal_name": name,
                "dba_name": _word(row.get("dba_name")),
                "usdot_number": dot,
                "address": address,
                "phone": _word(row.get("phone")),
                "power_units": trucks,
                "count_warning": warning,
                "straight_trucks": _count(row.get("truck_units")),
                "buses": _count(row.get("bus_units")),
                "drivers": drivers,
                "cdl_drivers": _count(row.get("total_cdl")),
                "operation": _word(row.get("classdef")),
                "hazmat": row.get("hm_ind") == "Y",
                "organization_type": _word(row.get("business_org_desc")),
                "safety_rating": _word(row.get("safety_rating")),
                "annual_miles": _count(row.get("mcs150_mileage")),
                "annual_miles_year": _word(row.get("mcs150_mileage_year")),
                "registered": _day(row.get("add_date")),
                "counts_filed": _day(row.get("mcs150_date")),
                "active": row.get("status_code") == "A",
                "company_officer_1": _word(row.get("company_officer_1")),
                "company_officer_2": _word(row.get("company_officer_2")),
                "record_url": (
                    "https://safer.fmcsa.dot.gov/query.asp?searchtype=ANY&query_type="
                    f"queryCarrierSnapshot&query_param=USDOT&query_string={dot}"
                ),
            }
            carriers.append(facts)
            items.append(
                Organization(
                    id=f"{self.provider_id}:{dot}",
                    provider=self.provider_id,
                    title=name[:300],
                    name=name[:300],
                    legal_name=name[:300],
                    headquarters=address,
                    identifiers={"usdot_number": dot},
                    url=str(facts["record_url"]),
                    attributes=facts,
                )
            )
        if rows and not carriers:
            raise UpstreamError(
                "The FMCSA register listed companies that could not be read, so this is not "
                "evidence that no company matches"
            )
        skipped = len(rows) - len(carriers)
        end = options.offset + len(rows)
        more = len(rows) == options.limit and (total is None or end < total)
        return AdapterResult(
            data={
                "carriers": carriers,
                "count": len(carriers),
                "total": total,
                "local_copy_imported": copied,
                "note": (
                    "Each company files its own counts. Check counts_filed. Power units include "
                    "leased trucks. Local fleets outside FMCSA rules may be missing."
                    + (
                        f" {doubtful} of these counts look like filing errors. See count_warning. "
                        "Add min_drivers to skip them."
                        if doubtful
                        else ""
                    )
                    + (f" {skipped} companies had no name and were left out." if skipped else "")
                    + (
                        " The total could not be read."
                        if total is None and options.include_total
                        else ""
                    )
                ),
            },
            primitives=items,
            source_urls=urls,
            page=Page(total=total, next_cursor=str(end) if more else None),
        )


class FindDatasets(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=200,
        description="The record and place, such as building permits Austin.",
    )
    column: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Keep tables with this word in a column name, such as contractor or area.",
    )
    limit: int = Field(default=10, ge=1, le=25)


class OpenDataFinder(SourceAdapter):
    """Search table names, descriptions and columns across every Socrata portal at once."""

    provider_id = "open-data-finder"
    host = "api.us.socrata.com"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._portals = {
            pub.host: pub for pub in publishers() if pub.platform == "socrata" and pub.sample
        }
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"datasets.find"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Data Finder",
            description=(
                "Find which city, county, state or federal table holds a fact: building "
                "permits, property records, licenses, inspections, violations and more."
            ),
            homepage="https://dev.socrata.com/docs/other/discovery",
            license="Check the license on each dataset before reuse.",
            attribution="Socrata Discovery API and each dataset's publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="datasets.find",
                    summary=(
                        "Find tables across all Socrata portals by topic, place and column, "
                        "ready to filter: building permits, property owners, square footage, "
                        "business licenses, inspections."
                    ),
                    input_model=FindDatasets,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "datasets.find" or not isinstance(options, FindDatasets):
            raise InvalidOptions("Expected datasets.find")
        response = await self._http.get(
            f"https://{self.host}/api/catalog/v1",
            params={"q": options.query, "only": "datasets", "limit": 60},
            headers={"X-App-Token": self._token} if self._token else None,
            allowed_hosts=(self.host,),
        )
        ensure_success(response, provider=self.provider_id)
        payload = as_object(response.json())
        results = payload.get("results")
        matched = optional_int(payload.get("resultSetSize"))
        if not isinstance(results, list) or (matched and not results):
            raise UpstreamError(
                "The Socrata catalog answer could not be read, so it is not evidence that no "
                "table holds this"
            )
        found: list[JsonValue] = []
        skipped = 0
        items: list[Primitive] = []
        other = 0
        wanted = options.column.casefold() if options.column else None
        for raw in results:
            row = _object(raw)
            resource = _object(row.get("resource"))
            host = _word(_object(row.get("metadata")).get("domain"))
            key, title = _word(resource.get("id")), _word(resource.get("name"))
            # Without its column names a table cannot be tested for the wanted column.
            untested = wanted and not isinstance(resource.get("columns_field_name"), list)
            if not key or not title or not host or untested:
                skipped += 1
                continue
            names = [str(n) for n in as_list(resource.get("columns_field_name") or [])]
            labels = [str(n) for n in as_list(resource.get("columns_name") or [])]
            kinds = [str(n) for n in as_list(resource.get("columns_datatype") or [])]
            if wanted and not any(wanted in n.casefold() for n in [*names, *labels]):
                continue
            pub = self._portals.get(host)
            if pub is None:
                other += 1
                continue
            if len(found) == options.limit:
                break
            columns = [
                {"id": n, "type": k}
                for n, k in zip_longest(names, kinds[: len(names)])
                if not n.startswith(":")
            ]
            updated = _word(resource.get("data_updated_at") or resource.get("updatedAt"))
            facts: dict[str, JsonValue] = {
                "provider": pub.id,
                "dataset_id": key,
                "title": title,
                "publisher": pub.name,
                "updated": updated[:10] if updated else None,
                "columns": cast(JsonValue, columns[:80]),
                "column_count": len(columns),
                "next_call": {
                    "provider": pub.id,
                    "capability": "records.query",
                    "options": {"dataset_id": key, "limit": 5},
                },
            }
            found.append(facts)
            items.append(
                Dataset(
                    id=f"{pub.id}:{key}",
                    provider=self.provider_id,
                    title=title[:300],
                    name=title[:300],
                    publisher=pub.name,
                    url=f"{pub.base}/d/{key}",
                    identifiers={"dataset_id": key, "portal": pub.id},
                    attributes={"next_call": facts["next_call"], "updated": facts["updated"]},
                )
            )
        if results and skipped == len(results):
            raise UpstreamError(
                "The Socrata catalog listed tables that could not be read, so this is not "
                "evidence that no table holds this"
            )
        return AdapterResult(
            data={
                "datasets": found,
                "count": len(found),
                "matches_on_unregistered_portals": other,
                "note": (
                    "Covers Socrata portals. Add filters to next_call using these column IDs. "
                    "For CKAN and Opendatasoft cities, find the portal with "
                    "search_capabilities and use its datasets.search."
                    + (f" {skipped} tables could not be read and were left out." if skipped else "")
                ),
            },
            primitives=items,
            source_urls=[response.url],
            upstream_status=response.status_code,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FmcsaCensusAdapter(settings, http), OpenDataFinder(settings, http)]
