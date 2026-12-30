"""DuckDB-powered zero-key bulk lakehouse adapters for B2B firmographics and headcount.

Four open-data adapters (requires optional ``pergamon[lakehouse]`` extra with ``duckdb``):
- ``overture-places``: Remote HTTP range reads over Overture Maps Places GeoParquet (AWS Open Data).
- ``foursquare-places``: Remote or local Parquet reads over Foursquare OS Places (Apache 2.0).
- ``dol-form5500``: Local Parquet store imported from public-domain DOL Form 5500 bulk CSV/ZIPs
  (exact benefit-plan participant counts for ~800k US employers).
- ``osha-ita``: Local Parquet store imported from public-domain OSHA ITA establishment CSVs
  (exact per-site annual average employee counts for ~350k US workplaces).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ProviderNotConfigured, UpstreamError
from pergamon.primitives import Observation, Organization, Place, Primitive
from pergamon.providers.base import EmptyOptions, SourceAdapter

OVERTURE_DEFAULT_RELEASE = "2026-12-16.0"
OVERTURE_BUCKET_BASE = "s3://overturemaps-us-west-2/release"
FOURSQUARE_DEFAULT_GLOB = (
    "hf://datasets/foursquare/fsq-os-places/release/dt=*/places/parquet/*.parquet"
)
FORM5500_PARQUET = "form5500.parquet"
OSHA_ITA_PARQUET = "osha_ita.parquet"
FMCSA_FLEETS_PARQUET = "fmcsa_fleets.parquet"
FAA_AIRCRAFT_PARQUET = "faa_aircraft.parquet"
HRSA_340B_PARQUET = "hrsa_340b.parquet"
FMCSA_FLEET_COLUMNS = (
    "dot_number legal_name dba_name phy_street phy_city phy_state phy_zip "
    "carrier_mailing_street carrier_mailing_city carrier_mailing_state "
    "carrier_mailing_zip carrier_mailing_country phone cell_phone fax email_address "
    "company_officer_1 company_officer_2 truck_units "
    "power_units bus_units total_drivers total_cdl classdef hm_ind business_org_desc "
    "safety_rating add_date mcs150_date mcs150_mileage mcs150_mileage_year status_code "
    "crgo_genfreight crgo_household crgo_metalsheet crgo_motoveh crgo_logpole crgo_bldgmat "
    "crgo_machlrg crgo_produce crgo_liqgas crgo_intermodal crgo_passengers crgo_oilfield "
    "crgo_livestock crgo_grainfeed crgo_coalcoke crgo_meat crgo_garbage crgo_usmail crgo_chem "
    "crgo_drybulk crgo_coldfood crgo_beverages crgo_paperprod crgo_utility crgo_farmsupp "
    "crgo_construct crgo_waterwell"
).split()
CUSTOM_TABLES_SUBDIR = "tables"
_TABLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_FAA_COLUMNS = {
    "master": {
        "nnumber": "n_number",
        "mfrmdlcode": "code",
        "yearmfr": "year_built",
        "typeregistrant": "owner_code",
        "name": "owner",
        "street": "street",
        "city": "city",
        "state": "state",
        "zipcode": "zip",
        "certissuedate": "issued",
        "typeaircraft": "type_aircraft",
        "typeengine": "type_engine",
        "statuscode": "status",
        "expirationdate": "expires",
    },
    "acftref": {"code": "code", "mfr": "make", "model": "model", "noseats": "seats"},
}


def _faa_day(column: str) -> str:
    digits = f"regexp_replace({column}, '[^0-9]', '', 'g')"
    return f"strftime(try_strptime({digits}, '%Y%m%d'), '%Y-%m-%d')"


# Status V is a valid FAA registration; import all registrant owner types.
_FAA_SELECT = f"""
SELECT 'N' || m.n_number AS tail_number, m.owner,
  CASE m.owner_code WHEN '1' THEN 'individual' WHEN '2' THEN 'partnership'
    WHEN '3' THEN 'corporation' WHEN '4' THEN 'co-owned' WHEN '5' THEN 'government'
    WHEN '7' THEN 'llc' ELSE 'non-citizen corporation' END AS owner_type,
  concat_ws(', ', m.street, concat_ws(' ', m.city, m.state, m.zip)) AS address,
  m.city, m.state, r.make, r.model, TRY_CAST(m.year_built AS INTEGER) AS year_built,
  TRY_CAST(r.seats AS INTEGER) AS seats,
  CASE WHEN m.type_aircraft = '6' THEN 'helicopter'
    WHEN m.type_engine IN ('4', '5') THEN 'jet' WHEN m.type_engine = '2' THEN 'turboprop'
    WHEN m.type_engine IN ('1', '7', '8') THEN 'piston' ELSE 'other' END AS aircraft_class,
  {_faa_day("m.issued")} AS registered, {_faa_day("m.expires")} AS registration_expires
FROM master m LEFT JOIN acftref r ON r.code = m.code
WHERE m.owner IS NOT NULL AND m.status = 'V'
"""
MAX_BBOX_SPAN_DEGREES = 2.0


def _sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def _import_duckdb() -> Any:
    try:
        return importlib.import_module("duckdb")
    except ImportError as exc:
        raise ProviderNotConfigured(
            "Install the optional lakehouse extra (`uv sync --extra lakehouse` or `pip install "
            "duckdb`)."
        ) from exc


def _connect_httpfs() -> Any:
    duckdb = _import_duckdb()
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")
    con.execute("SET s3_region='us-west-2';")
    return con


def _require_store_file(lakehouse_dir: Path | None, filename: str, import_hint: str) -> Path:
    if lakehouse_dir is None:
        raise ProviderNotConfigured(
            f"Set PERGAMON_LAKEHOUSE_DIR to a local directory and run: {import_hint}"
        )
    path = lakehouse_dir / filename
    if not path.is_file():
        raise ProviderNotConfigured(
            f"Local lakehouse file not found: {path}. Import it first with: {import_hint}"
        )
    return path


class BBoxPlacesInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    min_lon: float = Field(ge=-180.0, le=180.0, description="Western bounding-box longitude.")
    max_lon: float = Field(ge=-180.0, le=180.0, description="Eastern bounding-box longitude.")
    min_lat: float = Field(ge=-90.0, le=90.0, description="Southern bounding-box latitude.")
    max_lat: float = Field(ge=-90.0, le=90.0, description="Northern bounding-box latitude.")
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Optional case-insensitive business name filter.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum matching places to return.")

    @model_validator(mode="after")
    def _validate_bbox(self) -> BBoxPlacesInput:
        if self.min_lon >= self.max_lon:
            raise ValueError("min_lon must be less than max_lon.")
        if self.min_lat >= self.max_lat:
            raise ValueError("min_lat must be less than max_lat.")
        if (self.max_lon - self.min_lon) > MAX_BBOX_SPAN_DEGREES:
            raise ValueError(
                f"Longitude span must be <= {MAX_BBOX_SPAN_DEGREES} degrees to bound remote reads."
            )
        if (self.max_lat - self.min_lat) > MAX_BBOX_SPAN_DEGREES:
            raise ValueError(
                f"Latitude span must be <= {MAX_BBOX_SPAN_DEGREES} degrees to bound remote reads."
            )
        return self


class OverturePlacesInput(BBoxPlacesInput):
    category: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Optional category substring (for example, 'hvac', 'plumber', 'software').",
    )
    release: str = Field(
        default=OVERTURE_DEFAULT_RELEASE,
        pattern=r"^\d{4}-\d{2}-\d{2}\.\d+$",
        description="Overture Maps release tag on AWS Open Data.",
    )


class FoursquarePlacesInput(BBoxPlacesInput):
    country: str | None = Field(
        default=None,
        min_length=2,
        max_length=2,
        pattern=r"^[A-Za-z]{2}$",
        description="Optional ISO-2 country code filter (for example, 'US').",
    )


class Form5500SearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Case-insensitive employer/sponsor name substring.",
    )
    ein: str | None = Field(
        default=None,
        pattern=r"^\d{2}-?\d{7}$",
        description="Optional 9-digit Employer Identification Number (with or without dash).",
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Optional 2-letter US state code.",
    )
    min_participants: int | None = Field(
        default=None,
        ge=0,
        description="Optional minimum active participant count.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum matching plans to return.")

    @model_validator(mode="after")
    def _require_filter(self) -> Form5500SearchInput:
        if not self.query and not self.ein and not self.state:
            raise ValueError("Provide at least one of query, ein, or state.")
        return self


class OshaItaSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Case-insensitive company or establishment name substring.",
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Optional 2-letter US state code.",
    )
    naics_prefix: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="Optional NAICS industry code prefix (2 to 6 digits).",
    )
    min_employees: int | None = Field(
        default=None,
        ge=0,
        description="Optional minimum annual average employee count.",
    )
    limit: int = Field(
        default=20, ge=1, le=100, description="Maximum matching establishments to return."
    )

    @model_validator(mode="after")
    def _require_filter(self) -> OshaItaSearchInput:
        if not self.query and not self.state and not self.naics_prefix:
            raise ValueError("Provide at least one of query, state, or naics_prefix.")
        return self


def _format_overture_address(raw_addresses: Any) -> str | None:
    if not isinstance(raw_addresses, list) or not raw_addresses:
        return None
    first = raw_addresses[0]
    if not isinstance(first, dict):
        return None
    parts = [
        str(first.get(key)).strip()
        for key in ("freeform", "locality", "region", "postcode", "country")
        if first.get(key)
    ]
    return ", ".join(parts) if parts else None


class OverturePlacesAdapter(SourceAdapter):
    """Query Overture Maps Places GeoParquet on AWS Open Data via DuckDB range reads."""

    provider_id = "overture-places"

    def __init__(self, parquet_override: str | None = None) -> None:
        self._parquet_override = parquet_override
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Overture Maps Places (Parquet Lakehouse)",
            description=(
                "Query 60M+ global business locations, addresses, phones, websites, and "
                "categories via bounded DuckDB range reads over Overture Maps Open Data."
            ),
            homepage="https://overturemaps.org/",
            license="CDLA-Permissive-2.0 / ODbL (see Overture Maps attribution).",
            attribution="Overture Maps Foundation (AWS Registry of Open Data)",
            capabilities=(
                CapabilityDescriptor(
                    id="places.search",
                    input_model=OverturePlacesInput,
                    summary="Search Overture Places within a bounding box by name or category.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"places.search"}

    def _run_query(self, options: OverturePlacesInput) -> tuple[list[dict[str, Any]], str]:
        if self._parquet_override:
            duckdb = _import_duckdb()
            con = duckdb.connect()
            source = self._parquet_override
        else:
            con = _connect_httpfs()
            source = (
                f"{OVERTURE_BUCKET_BASE}/{options.release}/theme=places/type=place/*"
            )
        try:
            clauses = [
                "bbox.xmin BETWEEN ? AND ?",
                "bbox.ymin BETWEEN ? AND ?",
            ]
            params: list[Any] = [
                options.min_lon,
                options.max_lon,
                options.min_lat,
                options.max_lat,
            ]
            if options.query:
                clauses.append("lower(coalesce(names.primary, '')) LIKE ?")
                params.append(f"%{options.query.lower()}%")
            if options.category:
                clauses.append(
                    "(lower(coalesce(basic_category, '')) LIKE ? "
                    "OR lower(coalesce(taxonomy.primary, '')) LIKE ?)"
                )
                needle = f"%{options.category.lower()}%"
                params.extend([needle, needle])
            params.append(options.limit)

            sql = (
                "SELECT id, names.primary AS name, "
                "coalesce(taxonomy.primary, basic_category) AS category, "
                "confidence, operating_status, websites, phones, emails, socials, addresses, "
                "bbox.xmin AS lon, bbox.ymin AS lat "
                f"FROM read_parquet('{source}', hive_partitioning=1) "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY confidence DESC NULLS LAST "
                "LIMIT ?"
            )
            cursor = con.execute(sql, params)
            cols = [desc[0] for desc in cursor.description]
            rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
            return rows, source
        except Exception as exc:
            raise UpstreamError(f"Overture Maps query failed: {exc}") from exc
        finally:
            con.close()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "places.search" or not isinstance(options, OverturePlacesInput):
            raise UpstreamError("Expected places.search with OverturePlacesInput")
        rows, source = await asyncio.to_thread(self._run_query, options)
        primitives: list[Primitive] = []
        records_out: list[dict[str, JsonValue]] = []
        for row in rows:
            pid = str(row.get("id") or "")
            name = str(row.get("name") or "Unnamed place")
            category = str(row["category"]) if row.get("category") else None
            lon = float(row["lon"]) if row.get("lon") is not None else None
            lat = float(row["lat"]) if row.get("lat") is not None else None
            address = _format_overture_address(row.get("addresses"))
            websites = [str(w) for w in (row.get("websites") or []) if w]
            phones = [str(p) for p in (row.get("phones") or []) if p]
            emails = [str(e) for e in (row.get("emails") or []) if e]
            socials = [str(s) for s in (row.get("socials") or []) if s]
            confidence = float(row["confidence"]) if row.get("confidence") is not None else None
            operating_status = (
                str(row["operating_status"]) if row.get("operating_status") else None
            )

            primitives.append(
                Place(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{pid}",
                    title=name,
                    name=name,
                    latitude=lat,
                    longitude=lon,
                    address=address,
                    place_type=category,
                    url=websites[0] if websites else None,
                    identifiers={"overture_id": pid},
                    labels=["published_exact", "overture", *([category] if category else [])],
                    attributes={
                        "websites": list(websites),
                        "phones": list(phones),
                        "emails": list(emails),
                        "socials": list(socials),
                        "confidence": confidence,
                        "operating_status": operating_status,
                        "release": options.release,
                        "verification_tier": "published_exact",
                    },
                )
            )
            records_out.append(
                {
                    "id": pid,
                    "name": name,
                    "category": category,
                    "address": address,
                    "latitude": lat,
                    "longitude": lon,
                    "websites": list(websites),
                    "phones": list(phones),
                    "emails": list(emails),
                    "socials": list(socials),
                    "confidence": confidence,
                    "operating_status": operating_status,
                }
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "release": options.release,
                "count": len(records_out),
                "verification_tier": "published_exact",
                "places": records_out,
            },
            source_urls=[source],
            upstream_status=200,
        )


class FoursquarePlacesAdapter(SourceAdapter):
    """Query Foursquare Open Source Places (Apache 2.0) Parquet via DuckDB range reads."""

    provider_id = "foursquare-places"

    def __init__(
        self, lakehouse_dir: Path | None = None, parquet_override: str | None = None
    ) -> None:
        self._lakehouse_dir = lakehouse_dir
        self._parquet_override = parquet_override
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Foursquare Open Source Places (Parquet Lakehouse)",
            description=(
                "Query 100M+ global business POIs, addresses, phones, and websites from "
                "Foursquare OS Places (Apache 2.0) via bounded DuckDB range reads."
            ),
            homepage="https://huggingface.co/datasets/foursquare/fsq-os-places",
            license="Apache-2.0",
            attribution="Foursquare Open Source Places",
            capabilities=(
                CapabilityDescriptor(
                    id="places.search",
                    input_model=FoursquarePlacesInput,
                    summary="Search Foursquare OS Places within a bounding box.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"places.search"}

    def _run_query(self, options: FoursquarePlacesInput) -> tuple[list[dict[str, Any]], str]:
        local_dir = self._lakehouse_dir / "foursquare" if self._lakehouse_dir is not None else None
        if self._parquet_override:
            duckdb = _import_duckdb()
            con = duckdb.connect()
            source = self._parquet_override
        elif local_dir is not None and any(local_dir.glob("*.parquet")):
            duckdb = _import_duckdb()
            con = duckdb.connect()
            source = str(local_dir / "*.parquet")
        else:
            con = _connect_httpfs()
            source = FOURSQUARE_DEFAULT_GLOB

        try:
            clauses = [
                "longitude BETWEEN ? AND ?",
                "latitude BETWEEN ? AND ?",
            ]
            params: list[Any] = [
                options.min_lon,
                options.max_lon,
                options.min_lat,
                options.max_lat,
            ]
            if options.query:
                clauses.append("lower(coalesce(name, '')) LIKE ?")
                params.append(f"%{options.query.lower()}%")
            if options.country:
                clauses.append("upper(coalesce(country, '')) = ?")
                params.append(options.country.upper())
            params.append(options.limit)

            available = {
                str(r[0]).lower()
                for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{source}')").fetchall()
            }
            optional_cols = [
                col
                for col in ("email", "facebook_id", "instagram", "twitter")
                if col in available
            ]
            select_cols = (
                "fsq_place_id, name, latitude, longitude, address, locality, region, "
                "postcode, country, tel, website, fsq_category_labels"
                + (", " + ", ".join(optional_cols) if optional_cols else "")
            )
            sql = (
                f"SELECT {select_cols} "
                f"FROM read_parquet('{source}') "
                f"WHERE {' AND '.join(clauses)} "
                "LIMIT ?"
            )
            cursor = con.execute(sql, params)
            cols = [desc[0] for desc in cursor.description]
            rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
            return rows, source
        except Exception as exc:
            msg = str(exc)
            if "401" in msg or "Unauthorized" in msg:
                raise ProviderNotConfigured(
                    "Foursquare OS Places on Hugging Face requires accepting the free Apache-2.0 "
                    "dataset terms and setting HF_TOKEN, or placing local Parquet files in "
                    "PERGAMON_LAKEHOUSE_DIR/foursquare/. For zero-login remote reads, use "
                    "overture-places."
                ) from exc
            raise UpstreamError(f"Foursquare OS Places query failed: {exc}") from exc
        finally:
            con.close()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "places.search" or not isinstance(options, FoursquarePlacesInput):
            raise UpstreamError("Expected places.search with FoursquarePlacesInput")
        rows, source = await asyncio.to_thread(self._run_query, options)
        primitives: list[Primitive] = []
        records_out: list[dict[str, JsonValue]] = []
        for row in rows:
            pid = str(row.get("fsq_place_id") or "")
            name = str(row.get("name") or "Unnamed place")
            lat = float(row["latitude"]) if row.get("latitude") is not None else None
            lon = float(row["longitude"]) if row.get("longitude") is not None else None
            addr_parts = [
                str(row.get(k)).strip()
                for k in ("address", "locality", "region", "postcode", "country")
                if row.get(k)
            ]
            address = ", ".join(addr_parts) if addr_parts else None
            website = str(row["website"]) if row.get("website") else None
            tel = str(row["tel"]) if row.get("tel") else None
            email = str(row["email"]) if row.get("email") else None
            facebook_id = str(row["facebook_id"]) if row.get("facebook_id") else None
            instagram = str(row["instagram"]) if row.get("instagram") else None
            twitter = str(row["twitter"]) if row.get("twitter") else None
            raw_cats = row.get("fsq_category_labels")
            cats = [str(c) for c in raw_cats] if isinstance(raw_cats, list) else []
            extra_fsq: dict[str, JsonValue] = {
                k: v
                for k, v in (
                    ("email", email),
                    ("facebook_id", facebook_id),
                    ("instagram", instagram),
                    ("twitter", twitter),
                )
                if v is not None
            }

            primitives.append(
                Place(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{pid}",
                    title=name,
                    name=name,
                    latitude=lat,
                    longitude=lon,
                    address=address,
                    place_type=cats[0] if cats else None,
                    url=website,
                    identifiers={"fsq_place_id": pid},
                    labels=["published_exact", "foursquare"],
                    attributes={
                        "website": website,
                        "phone": tel,
                        "categories": list(cats),
                        "country": str(row["country"]) if row.get("country") else None,
                        "verification_tier": "published_exact",
                        **extra_fsq,
                    },
                )
            )
            records_out.append(
                {
                    "fsq_place_id": pid,
                    "name": name,
                    "address": address,
                    "latitude": lat,
                    "longitude": lon,
                    "website": website,
                    "phone": tel,
                    "categories": list(cats),
                    **extra_fsq,
                }
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "count": len(records_out),
                "verification_tier": "published_exact",
                "places": records_out,
            },
            source_urls=[source],
            upstream_status=200,
        )


class DolForm5500Adapter(SourceAdapter):
    """Query locally imported DOL Form 5500 benefit plans for verified US employer headcount."""

    provider_id = "dol-form5500"

    def __init__(self, lakehouse_dir: Path | None) -> None:
        self._lakehouse_dir = lakehouse_dir
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DOL Form 5500 Benefit Plans (Local Lakehouse)",
            description=(
                "Query locally imported U.S. Department of Labor Form 5500 bulk filings "
                "for exact employer EINs, plan years, and active participant headcount floors."
            ),
            homepage="https://www.dol.gov/agencies/ebsa/about-ebsa/our-activities/public-disclosure/foia/form-5500-datasets",
            license="U.S. Government public-domain data (DOL EBSA).",
            attribution="U.S. Department of Labor — EBSA Form 5500",
            capabilities=(
                CapabilityDescriptor(
                    id="plans.search",
                    input_model=Form5500SearchInput,
                    summary="Search imported DOL Form 5500 employer plans and participant counts.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"plans.search"}

    def check_configuration(self) -> None:
        _require_store_file(
            self._lakehouse_dir,
            FORM5500_PARQUET,
            "pergamon lakehouse import form5500 --file <f_5500.csv-or-zip>",
        )

    def _run_query(self, options: Form5500SearchInput) -> tuple[list[dict[str, Any]], str]:
        path = _require_store_file(
            self._lakehouse_dir,
            FORM5500_PARQUET,
            "pergamon lakehouse import form5500 --file <f_5500.csv-or-zip>",
        )
        duckdb = _import_duckdb()
        con = duckdb.connect()
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if options.query:
                clauses.append("lower(coalesce(sponsor_name, '')) LIKE ?")
                params.append(f"%{options.query.lower()}%")
            if options.ein:
                clean_ein = options.ein.replace("-", "")
                clauses.append("replace(coalesce(ein, ''), '-', '') = ?")
                params.append(clean_ein)
            if options.state:
                clauses.append("upper(coalesce(state, '')) = ?")
                params.append(options.state.upper())
            if options.min_participants is not None:
                clauses.append("coalesce(active_participants, 0) >= ?")
                params.append(options.min_participants)
            params.append(options.limit)

            available = {
                str(r[0]).lower()
                for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()
            }
            optional_cols = [
                col
                for col in (
                    "street",
                    "phone",
                    "admin_name",
                    "admin_phone",
                    "sponsor_signer",
                    "admin_signer",
                )
                if col in available
            ]
            select_cols = (
                "ack_id, sponsor_name, ein, plan_name, plan_year, city, state, zip, "
                "active_participants, total_participants"
                + (", " + ", ".join(optional_cols) if optional_cols else "")
            )
            sql = (
                f"SELECT {select_cols} "
                f"FROM read_parquet('{path}') "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY active_participants DESC NULLS LAST "
                "LIMIT ?"
            )
            cursor = con.execute(sql, params)
            cols = [desc[0] for desc in cursor.description]
            rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
            return rows, path.as_uri()
        except Exception as exc:
            raise UpstreamError(f"DOL Form 5500 query failed: {exc}") from exc
        finally:
            con.close()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "plans.search" or not isinstance(options, Form5500SearchInput):
            raise UpstreamError("Expected plans.search with Form5500SearchInput")
        rows, source_uri = await asyncio.to_thread(self._run_query, options)
        primitives: list[Primitive] = []
        out: list[dict[str, JsonValue]] = []
        for idx, row in enumerate(rows):
            ack_id = str(row.get("ack_id") or idx)
            sponsor = str(row.get("sponsor_name") or "Unknown sponsor")
            ein = str(row["ein"]) if row.get("ein") else None
            hq_parts = [
                str(row[k]) for k in ("street", "city", "state", "zip") if row.get(k)
            ]
            hq = ", ".join(hq_parts) if hq_parts else None
            active = (
                int(row["active_participants"])
                if row.get("active_participants") is not None
                else None
            )
            total = (
                int(row["total_participants"])
                if row.get("total_participants") is not None
                else None
            )
            plan_year = str(row["plan_year"]) if row.get("plan_year") else None
            plan_name = str(row["plan_name"]) if row.get("plan_name") else None
            contact_fields: dict[str, JsonValue] = {
                k: str(row[k])
                for k in ("phone", "admin_name", "admin_phone", "sponsor_signer", "admin_signer")
                if row.get(k)
            }

            primitives.append(
                Organization(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{ack_id}",
                    title=sponsor,
                    name=sponsor,
                    headquarters=hq,
                    identifiers={**({"ein": ein} if ein else {}), "ack_id": ack_id},
                    labels=["statutory", "form5500", "headcount_floor"],
                    attributes={
                        "plan_name": plan_name,
                        "plan_year": plan_year,
                        "active_participants": active,
                        "total_participants": total,
                        "verification_tier": "statutory",
                        **contact_fields,
                    },
                )
            )
            out.append(
                {
                    "ack_id": ack_id,
                    "sponsor_name": sponsor,
                    "ein": ein,
                    "plan_name": plan_name,
                    "plan_year": plan_year,
                    "headquarters": hq,
                    "active_participants": active,
                    "total_participants": total,
                    **contact_fields,
                }
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "count": len(out),
                "verification_tier": "statutory",
                "plans": out,
            },
            source_urls=[source_uri],
            upstream_status=200,
        )


class OshaItaAdapter(SourceAdapter):
    """Query locally imported OSHA ITA establishment data for exact site employee counts."""

    provider_id = "osha-ita"

    def __init__(self, lakehouse_dir: Path | None) -> None:
        self._lakehouse_dir = lakehouse_dir
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OSHA ITA Establishment Headcounts (Local Lakehouse)",
            description=(
                "Query locally imported OSHA Injury Tracking Application (ITA) summary files "
                "for exact annual average employee counts and NAICS codes per physical site."
            ),
            homepage="https://www.osha.gov/establishment-specific-data",
            license="U.S. Government public-domain data (OSHA).",
            attribution="U.S. Occupational Safety and Health Administration (ITA)",
            capabilities=(
                CapabilityDescriptor(
                    id="establishments.search",
                    input_model=OshaItaSearchInput,
                    summary="Search imported OSHA ITA sites and annual average employee counts.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"establishments.search"}

    def check_configuration(self) -> None:
        _require_store_file(
            self._lakehouse_dir,
            OSHA_ITA_PARQUET,
            "pergamon lakehouse import osha-ita --file <ita_summary.csv>",
        )

    def _run_query(self, options: OshaItaSearchInput) -> tuple[list[dict[str, Any]], str]:
        path = _require_store_file(
            self._lakehouse_dir,
            OSHA_ITA_PARQUET,
            "pergamon lakehouse import osha-ita --file <ita_summary.csv>",
        )
        duckdb = _import_duckdb()
        con = duckdb.connect()
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if options.query:
                clauses.append(
                    "(lower(coalesce(company_name, '')) LIKE ? "
                    "OR lower(coalesce(establishment_name, '')) LIKE ?)"
                )
                needle = f"%{options.query.lower()}%"
                params.extend([needle, needle])
            if options.state:
                clauses.append("upper(coalesce(state, '')) = ?")
                params.append(options.state.upper())
            if options.naics_prefix:
                clauses.append("coalesce(naics_code, '') LIKE ?")
                params.append(f"{options.naics_prefix}%")
            if options.min_employees is not None:
                clauses.append("coalesce(annual_average_employees, 0) >= ?")
                params.append(options.min_employees)
            params.append(options.limit)

            sql = (
                "SELECT establishment_id, company_name, establishment_name, street_address, "
                "city, state, zip_code, naics_code, annual_average_employees, "
                "total_hours_worked, year_filing_for "
                f"FROM read_parquet('{path}') "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY annual_average_employees DESC NULLS LAST "
                "LIMIT ?"
            )
            cursor = con.execute(sql, params)
            cols = [desc[0] for desc in cursor.description]
            rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
            return rows, path.as_uri()
        except Exception as exc:
            raise UpstreamError(f"OSHA ITA query failed: {exc}") from exc
        finally:
            con.close()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "establishments.search" or not isinstance(options, OshaItaSearchInput):
            raise UpstreamError("Expected establishments.search with OshaItaSearchInput")
        rows, source_uri = await asyncio.to_thread(self._run_query, options)
        primitives: list[Primitive] = []
        out: list[dict[str, JsonValue]] = []
        for idx, row in enumerate(rows):
            est_id = str(row.get("establishment_id") or idx)
            company = str(row.get("company_name") or row.get("establishment_name") or "Unknown")
            est_name = str(row.get("establishment_name") or company)
            hq_parts = [
                str(row[k])
                for k in ("street_address", "city", "state", "zip_code")
                if row.get(k)
            ]
            hq = ", ".join(hq_parts) if hq_parts else None
            naics = str(row["naics_code"]) if row.get("naics_code") else None
            employees = (
                int(row["annual_average_employees"])
                if row.get("annual_average_employees") is not None
                else None
            )
            hours = (
                int(row["total_hours_worked"])
                if row.get("total_hours_worked") is not None
                else None
            )
            year = str(row["year_filing_for"]) if row.get("year_filing_for") else None

            primitives.append(
                Organization(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{est_id}",
                    title=f"{company} — {est_name}",
                    name=company,
                    headquarters=hq,
                    industry=naics,
                    identifiers={
                        "osha_establishment_id": est_id,
                        **({"naics": naics} if naics else {}),
                    },
                    labels=["statutory", "osha_ita", "site_headcount"],
                    attributes={
                        "establishment_name": est_name,
                        "annual_average_employees": employees,
                        "total_hours_worked": hours,
                        "year_filing_for": year,
                        "naics_code": naics,
                        "verification_tier": "statutory",
                    },
                )
            )
            out.append(
                {
                    "establishment_id": est_id,
                    "company_name": company,
                    "establishment_name": est_name,
                    "address": hq,
                    "naics_code": naics,
                    "annual_average_employees": employees,
                    "total_hours_worked": hours,
                    "year_filing_for": year,
                }
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "count": len(out),
                "verification_tier": "statutory",
                "establishments": out,
                "note": (
                    "Each row is one site, with the yearly average of its employees. Only larger "
                    "sites and some industries must file. This file holds injuries and no OSHA "
                    "inspections, violations or fines."
                ),
            },
            source_urls=[source_uri],
            upstream_status=200,
        )


def import_form5500(source_file: Path, store_dir: Path) -> dict[str, JsonValue]:
    """Convert a public-domain DOL Form 5500 CSV or ZIP into compressed local Parquet."""
    duckdb = _import_duckdb()
    store_dir.mkdir(parents=True, exist_ok=True)
    target = store_dir / FORM5500_PARQUET

    csv_path = source_file
    extracted_tmp: Path | None = None
    if source_file.suffix.lower() == ".zip":
        with zipfile.ZipFile(source_file) as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_names:
                raise ValueError("ZIP archive contains no CSV file.")
            extracted_tmp = store_dir / "_tmp_form5500.csv"
            with zf.open(csv_names[0]) as src, extracted_tmp.open("wb") as dst:
                dst.write(src.read())
            csv_path = extracted_tmp

    con = duckdb.connect()
    try:
        raw_cols = {
            row[0].upper(): row[0]
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_csv_auto('{csv_path}', ignore_errors=true)"
            ).fetchall()
        }

        def _pick(*candidates: str, cast_int: bool = False) -> str:
            for c in candidates:
                if c in raw_cols:
                    expr = f'"{raw_cols[c]}"'
                    return f"TRY_CAST({expr} AS BIGINT)" if cast_int else f"CAST({expr} AS VARCHAR)"
            return "NULL::BIGINT" if cast_int else "NULL::VARCHAR"

        sql = (
            f"COPY ("
            f"SELECT {_pick('ACK_ID')} AS ack_id, "
            f"{_pick('SPONSOR_DFE_NAME', 'SPONS_DFE_PN', 'SPONSOR_NAME')} AS sponsor_name, "
            f"{_pick('SPONS_DFE_EIN', 'EIN')} AS ein, "
            f"{_pick('PLAN_NAME')} AS plan_name, "
            f"{_pick('FORM_PLAN_YEAR_BEGIN_DATE', 'PLAN_YEAR')} AS plan_year, "
            f"{_pick('SPONS_DFE_MAIL_US_ADDRESS1', 'STREET_ADDRESS', 'ADDRESS')} AS street, "
            f"{_pick('SPONS_DFE_MAIL_US_CITY', 'CITY')} AS city, "
            f"{_pick('SPONS_DFE_MAIL_US_STATE', 'STATE')} AS state, "
            f"{_pick('SPONS_DFE_MAIL_US_ZIP', 'ZIP')} AS zip, "
            f"{_pick('SPONS_DFE_PHONE_NUM', 'PHONE')} AS phone, "
            f"{_pick('ADMIN_NAME')} AS admin_name, "
            f"{_pick('ADMIN_PHONE_NUM')} AS admin_phone, "
            f"{_pick('SPONS_SIGNED_NAME')} AS sponsor_signer, "
            f"{_pick('ADMIN_SIGNED_NAME')} AS admin_signer, "
            f"{_pick('TOT_ACTIVE_PARTCP_CNT', 'ACTIVE_PARTICIPANTS', cast_int=True)} "
            f"AS active_participants, "
            f"{_pick('TOT_PARTCP_BOY_CNT', 'TOTAL_PARTICIPANTS', cast_int=True)} "
            f"AS total_participants "
            f"FROM read_csv_auto('{csv_path}', ignore_errors=true)"
            f") TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        con.execute(sql)
        count_row = con.execute(f"SELECT count(*) FROM read_parquet('{target}')").fetchone()
        row_count = int(count_row[0]) if count_row else 0
        return {
            "dataset": "form5500",
            "output_path": str(target),
            "row_count": row_count,
            "imported_at": datetime.now(UTC).isoformat(),
        }
    finally:
        con.close()
        if extracted_tmp is not None and extracted_tmp.exists():
            extracted_tmp.unlink()


def import_osha_ita(source_file: Path, store_dir: Path) -> dict[str, JsonValue]:
    """Convert a public-domain OSHA ITA summary CSV into compressed local Parquet."""
    duckdb = _import_duckdb()
    store_dir.mkdir(parents=True, exist_ok=True)
    target = store_dir / OSHA_ITA_PARQUET

    con = duckdb.connect()
    try:
        raw_cols = {
            row[0].lower(): row[0]
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_csv_auto('{source_file}', ignore_errors=true)"
            ).fetchall()
        }

        def _pick(*candidates: str, cast_int: bool = False) -> str:
            for c in candidates:
                if c in raw_cols:
                    expr = f'"{raw_cols[c]}"'
                    return f"TRY_CAST({expr} AS BIGINT)" if cast_int else f"CAST({expr} AS VARCHAR)"
            return "NULL::BIGINT" if cast_int else "NULL::VARCHAR"

        sql = (
            f"COPY ("
            f"SELECT {_pick('id', 'establishment_id')} AS establishment_id, "
            f"{_pick('company_name')} AS company_name, "
            f"{_pick('establishment_name')} AS establishment_name, "
            f"{_pick('street_address')} AS street_address, "
            f"{_pick('city')} AS city, "
            f"{_pick('state')} AS state, "
            f"{_pick('zip_code', 'zip')} AS zip_code, "
            f"{_pick('naics_code')} AS naics_code, "
            f"{_pick('annual_average_employees', cast_int=True)} AS annual_average_employees, "
            f"{_pick('total_hours_worked', cast_int=True)} AS total_hours_worked, "
            f"{_pick('year_filing_for')} AS year_filing_for "
            f"FROM read_csv_auto('{source_file}', ignore_errors=true)"
            f") TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        con.execute(sql)
        count_row = con.execute(f"SELECT count(*) FROM read_parquet('{target}')").fetchone()
        row_count = int(count_row[0]) if count_row else 0
        return {
            "dataset": "osha-ita",
            "output_path": str(target),
            "row_count": row_count,
            "imported_at": datetime.now(UTC).isoformat(),
        }
    finally:
        con.close()


def import_fmcsa_fleets(source_file: Path, store_dir: Path) -> dict[str, JsonValue]:
    """Convert the FMCSA Company Census CSV into local Parquet for fleet searches."""
    duckdb = _import_duckdb()
    store_dir.mkdir(parents=True, exist_ok=True)
    target = store_dir / FMCSA_FLEETS_PARQUET
    partial = target.with_suffix(".partial")
    con = duckdb.connect()
    try:
        reader = "read_csv(?, header=true, all_varchar=true, ignore_errors=true)"
        header = con.execute(f"DESCRIBE SELECT * FROM {reader}", [str(source_file)]).fetchall()
        present = {row[0].lower(): row[0] for row in header}
        if missing := {"dot_number", "legal_name", "power_units", "phy_state"} - present.keys():
            raise ValueError(f"Not the FMCSA Company Census file. Missing {sorted(missing)}")
        keep = [c for c in FMCSA_FLEET_COLUMNS if c in present]
        picked = ", ".join(f'nullif(trim("{present[c]}"), \'\') AS "{c}"' for c in keep)
        absent = ", ".join(
            f'NULL::VARCHAR AS "{c}"' for c in FMCSA_FLEET_COLUMNS if c not in present
        )
        columns = f"{picked}, {absent}" if absent else picked
        con.execute(
            f"COPY (SELECT {columns} FROM {reader}) TO '{_sql_path(partial)}' "
            "(FORMAT PARQUET, COMPRESSION ZSTD)",
            [str(source_file)],
        )
        count_row = con.execute("SELECT count(*) FROM read_parquet(?)", [str(partial)]).fetchone()
        partial.replace(target)
        return {
            "dataset": "fmcsa-fleets",
            "output_path": str(target),
            "row_count": int(count_row[0]) if count_row else 0,
            "imported_at": datetime.now(UTC).isoformat(),
        }
    finally:
        con.close()


def query_fmcsa_fleets(
    path: Path, where: str, bound: list[str | int | float | bool], limit: int, offset: int
) -> tuple[list[dict[str, JsonValue]], int]:
    """Rows and the full matching count from the local copy, largest fleets first."""
    con = _import_duckdb().connect()
    try:
        source = f"FROM read_parquet(?) WHERE {where}"
        cursor = con.execute(
            f"SELECT * {source} ORDER BY TRY_CAST(power_units AS DOUBLE) DESC NULLS LAST, "
            "dot_number LIMIT ? OFFSET ?",
            [str(path), *bound, limit, offset],
        )
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        total = con.execute(f"SELECT count(*) {source}", [str(path), *bound]).fetchone()
        return rows, int(total[0]) if total else 0
    finally:
        con.close()


def import_faa_aircraft(source_file: Path, store_dir: Path) -> dict[str, JsonValue]:
    """Join the FAA register to its model list and keep aircraft owned by organizations."""
    duckdb = _import_duckdb()
    store_dir.mkdir(parents=True, exist_ok=True)
    target = store_dir / FAA_AIRCRAFT_PARQUET
    partial = target.with_suffix(".partial")
    con = duckdb.connect()
    try:
        with tempfile.TemporaryDirectory(dir=store_dir) as scratch:
            for name in ("MASTER.txt", "ACFTREF.txt"):
                with zipfile.ZipFile(source_file) as archive:
                    member = next(
                        (m for m in archive.namelist() if m.upper().endswith(name.upper())), None
                    )
                    if member is None:
                        raise ValueError(f"Not the FAA ReleasableAircraft.zip file. Missing {name}")
                    with archive.open(member) as packed, (Path(scratch) / name).open("wb") as out:
                        shutil.copyfileobj(packed, out)
                # Fields are padded with spaces and quotes inside names are not escaped.
                reader = (
                    f"read_csv('{_sql_path(Path(scratch) / name)}', header=true, "
                    "all_varchar=true, quote='', escape='', delim=',', ignore_errors=true, "
                    "null_padding=true, strict_mode=false)"
                )
                table = name.split(".")[0].lower()
                header = con.execute(f"DESCRIBE SELECT * FROM {reader}").fetchall()
                named = {re.sub(r"[^a-z]", "", row[0].lower()): row[0] for row in header}
                wanted = _FAA_COLUMNS[table]
                if missing := wanted.keys() - named.keys():
                    raise ValueError(f"The FAA file changed. {name} lacks {sorted(missing)}")
                picked = ", ".join(
                    f'nullif(trim("{named[key]}"), \'\') AS {alias}'
                    for key, alias in wanted.items()
                )
                con.execute(f"CREATE TABLE {table} AS SELECT {picked} FROM {reader}")
        con.execute(
            f"COPY ({_FAA_SELECT}) TO '{_sql_path(partial)}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        count_row = con.execute("SELECT count(*) FROM read_parquet(?)", [str(partial)]).fetchone()
        partial.replace(target)
        return {
            "dataset": "faa-aircraft",
            "output_path": str(target),
            "row_count": int(count_row[0]) if count_row else 0,
            "imported_at": datetime.now(UTC).isoformat(),
        }
    finally:
        con.close()


def _faa_page(
    path: Path, inner: str, bound: list[Any], order: str, limit: int, offset: int
) -> tuple[list[dict[str, JsonValue]], int]:
    con = _import_duckdb().connect()
    try:
        cursor = con.execute(
            f"SELECT * FROM ({inner}) ORDER BY {order} LIMIT ? OFFSET ?",
            [str(path), *bound, limit, offset],
        )
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        total = con.execute(f"SELECT count(*) FROM ({inner})", [str(path), *bound]).fetchone()
        return rows, int(total[0]) if total else 0
    finally:
        con.close()


def query_faa_aircraft(
    path: Path, where: str, bound: list[str | int | float | bool], limit: int, offset: int
) -> tuple[list[dict[str, JsonValue]], int]:
    inner = f"SELECT * FROM read_parquet(?) WHERE {where}"
    return _faa_page(
        path, inner, list(bound), "registered DESC NULLS LAST, tail_number", limit, offset
    )


def query_faa_owners(
    path: Path,
    where: str,
    bound: list[str | int | float | bool],
    min_aircraft: int,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, JsonValue]], int]:
    """Count matching aircraft for each owner name and address."""
    inner = (
        "SELECT owner, any_value(address) AS address, city, state, count(*) AS aircraft, "
        "count(*) FILTER (WHERE aircraft_class = 'jet') AS jets, "
        "count(*) FILTER (WHERE aircraft_class = 'helicopter') AS helicopters, "
        "max(registered) AS latest_registration, any_value(owner_type) AS owner_type "
        f"FROM read_parquet(?) WHERE {where} GROUP BY owner, city, state HAVING count(*) >= ?"
    )
    return _faa_page(
        path, inner, [*bound, min_aircraft], "aircraft DESC, owner, city, state", limit, offset
    )


def lakehouse_status(store_dir: Path | None) -> dict[str, JsonValue]:
    """Report which local lakehouse Parquet stores are present and ready."""
    duckdb_installed = True
    try:
        importlib.import_module("duckdb")
    except ImportError:
        duckdb_installed = False

    def _file_info(name: str) -> dict[str, JsonValue]:
        if store_dir is None:
            return {"present": False, "path": None, "size_bytes": 0}
        p = store_dir / name
        if not p.is_file():
            return {"present": False, "path": str(p), "size_bytes": 0}
        return {"present": True, "path": str(p), "size_bytes": p.stat().st_size}

    return {
        "duckdb_installed": duckdb_installed,
        "lakehouse_dir": str(store_dir) if store_dir is not None else None,
        "remote_providers": ["overture-places", "foursquare-places"],
        "local_stores": {
            "dol-form5500": _file_info(FORM5500_PARQUET),
            "osha-ita": _file_info(OSHA_ITA_PARQUET),
            "fmcsa-fleets": _file_info(FMCSA_FLEETS_PARQUET),
            "faa-aircraft": _file_info(FAA_AIRCRAFT_PARQUET),
            "hrsa-340b": _file_info(HRSA_340B_PARQUET),
        },
    }


def build_adapters(lakehouse_dir: Path | None) -> list[SourceAdapter]:
    return [
        OverturePlacesAdapter(),
        FoursquarePlacesAdapter(lakehouse_dir),
        DolForm5500Adapter(lakehouse_dir),
        OshaItaAdapter(lakehouse_dir),
        LakehouseTableAdapter(lakehouse_dir),
    ]


class LakehouseQueryInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    table: str = Field(
        pattern=r"^[a-z][a-z0-9_-]{1,63}$",
        description="Registered custom lakehouse table name (for example, fl_lodging).",
    )
    contains: dict[str, str] = Field(
        default_factory=dict,
        description="Case-insensitive substring filters keyed by column name.",
    )
    min_value: dict[str, float] = Field(
        default_factory=dict,
        description="Minimum numeric threshold filters keyed by column name (e.g. {'rooms': 100}).",
    )
    max_value: dict[str, float] = Field(
        default_factory=dict,
        description="Maximum numeric threshold filters keyed by column name.",
    )
    sort_by: str | None = Field(
        default=None,
        max_length=128,
        description="Optional column name to sort descending (numeric when possible).",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum matching rows to return.")


def register_table(
    name: str,
    source_file: Path,
    store_dir: Path,
    *,
    description: str | None = None,
) -> dict[str, JsonValue]:
    """Import any public CSV, ZIP-of-CSV, or Parquet file as a queryable lakehouse table."""
    if not _TABLE_NAME_RE.fullmatch(name):
        raise ValueError(
            "Table name must be 2-64 lowercase letters, digits, hyphens, or underscores."
        )
    duckdb = _import_duckdb()
    tables_dir = store_dir / CUSTOM_TABLES_SUBDIR
    tables_dir.mkdir(parents=True, exist_ok=True)
    target = tables_dir / f"{name}.parquet"

    input_path = source_file
    extracted_tmp: Path | None = None
    suffix = source_file.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(source_file) as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_names:
                raise ValueError("ZIP archive contains no CSV file.")
            extracted_tmp = tables_dir / f"_tmp_{name}.csv"
            with zf.open(csv_names[0]) as src, extracted_tmp.open("wb") as dst:
                dst.write(src.read())
            input_path = extracted_tmp

    con = duckdb.connect()
    try:
        if input_path.suffix.lower() == ".parquet":
            con.execute(
                f"COPY (SELECT * FROM read_parquet('{input_path}')) "
                f"TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
        else:
            con.execute(
                f"COPY (SELECT * FROM read_csv_auto('{input_path}', ignore_errors=true)) "
                f"TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
        cols = [
            str(row[0])
            for row in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{target}')").fetchall()
        ]
        count_row = con.execute(f"SELECT count(*) FROM read_parquet('{target}')").fetchone()
        row_count = int(count_row[0]) if count_row else 0
        meta: dict[str, JsonValue] = {
            "table": name,
            "description": description,
            "source_file": source_file.name,
            "output_path": str(target),
            "columns": list(cols),
            "row_count": row_count,
            "imported_at": datetime.now(UTC).isoformat(),
        }
        (tables_dir / f"{name}.meta.json").write_text(json.dumps(meta, indent=2) + "\n")
        return meta
    finally:
        con.close()
        if extracted_tmp is not None and extracted_tmp.exists():
            extracted_tmp.unlink()


class LakehouseTableAdapter(SourceAdapter):
    """Query any user-registered public CSV/ZIP/Parquet table in PERGAMON_LAKEHOUSE_DIR/tables."""

    provider_id = "lakehouse-table"

    def __init__(self, lakehouse_dir: Path | None) -> None:
        self._lakehouse_dir = lakehouse_dir
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Custom Local Lakehouse Tables (DuckDB)",
            description=(
                "List and query user-registered local CSV, ZIP, or Parquet tables created with "
                "`pergamon lakehouse register` (for example, hotel room counts, licensing "
                "extracts, or property rolls)."
            ),
            homepage="https://duckdb.org/",
            license="User-imported public open datasets.",
            attribution="Local registered public dataset table",
            capabilities=(
                CapabilityDescriptor(
                    id="tables.list",
                    input_model=EmptyOptions,
                    summary="List locally registered custom lakehouse tables and their columns.",
                ),
                CapabilityDescriptor(
                    id="rows.query",
                    input_model=LakehouseQueryInput,
                    summary="Filter and sort rows in a registered custom lakehouse table.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"tables.list", "rows.query"}

    def check_configuration(self) -> None:
        if self._lakehouse_dir is None:
            raise ProviderNotConfigured(
                "Set PERGAMON_LAKEHOUSE_DIR and register a public file with: "
                "pergamon lakehouse register <name> --file <csv-or-zip>"
            )

    def _list_tables(self) -> list[dict[str, JsonValue]]:
        if self._lakehouse_dir is None:
            raise ProviderNotConfigured(
                "Set PERGAMON_LAKEHOUSE_DIR and register a public file with: "
                "pergamon lakehouse register <name> --file <csv-or-zip>"
            )
        tables_dir = self._lakehouse_dir / CUSTOM_TABLES_SUBDIR
        if not tables_dir.is_dir():
            return []
        entries: list[dict[str, JsonValue]] = []
        for parquet in sorted(tables_dir.glob("*.parquet")):
            name = parquet.stem
            meta_file = tables_dir / f"{name}.meta.json"
            if meta_file.is_file():
                try:
                    loaded = json.loads(meta_file.read_text())
                    if isinstance(loaded, dict):
                        entries.append(loaded)
                        continue
                except json.JSONDecodeError:
                    pass
            entries.append({"table": name, "output_path": str(parquet), "columns": []})
        return entries

    def _query_table(self, options: LakehouseQueryInput) -> tuple[list[dict[str, Any]], str]:
        if self._lakehouse_dir is None:
            raise ProviderNotConfigured(
                "Set PERGAMON_LAKEHOUSE_DIR and register a public file with: "
                "pergamon lakehouse register <name> --file <csv-or-zip>"
            )
        target = self._lakehouse_dir / CUSTOM_TABLES_SUBDIR / f"{options.table}.parquet"
        if not target.is_file():
            raise ProviderNotConfigured(
                f"Lakehouse table '{options.table}' not found at {target}. "
                f"Register it with: pergamon lakehouse register {options.table} --file <file>"
            )
        duckdb = _import_duckdb()
        con = duckdb.connect()
        try:
            schema = {
                str(row[0]): str(row[0])
                for row in con.execute(
                    f"DESCRIBE SELECT * FROM read_parquet('{target}')"
                ).fetchall()
            }
            schema_lower = {k.lower(): k for k in schema}

            def _resolve_col(col_name: str) -> str:
                actual = schema.get(col_name) or schema_lower.get(col_name.lower())
                if actual is None:
                    raise UpstreamError(
                        f"Unknown column '{col_name}' in table '{options.table}'. "
                        f"Available columns: {', '.join(sorted(schema))}"
                    )
                return '"' + actual.replace('"', '""') + '"'

            clauses: list[str] = []
            params: list[Any] = []
            for col, needle in options.contains.items():
                clauses.append(f"lower(coalesce(CAST({_resolve_col(col)} AS VARCHAR), '')) LIKE ?")
                params.append(f"%{needle.lower()}%")
            for col, threshold in options.min_value.items():
                clauses.append(f"TRY_CAST({_resolve_col(col)} AS DOUBLE) >= ?")
                params.append(threshold)
            for col, threshold in options.max_value.items():
                clauses.append(f"TRY_CAST({_resolve_col(col)} AS DOUBLE) <= ?")
                params.append(threshold)

            where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            order_sql = ""
            if options.sort_by:
                col_expr = _resolve_col(options.sort_by)
                order_sql = f" ORDER BY TRY_CAST({col_expr} AS DOUBLE) DESC NULLS LAST"
            params.append(options.limit)

            sql = f"SELECT * FROM read_parquet('{target}'){where_sql}{order_sql} LIMIT ?"
            cursor = con.execute(sql, params)
            cols = [desc[0] for desc in cursor.description]
            rows = [dict(zip(cols, rec, strict=True)) for rec in cursor.fetchall()]
            return rows, target.as_uri()
        except (UpstreamError, ProviderNotConfigured):
            raise
        except Exception as exc:
            raise UpstreamError(f"Lakehouse table query failed: {exc}") from exc
        finally:
            con.close()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        now = datetime.now(UTC)
        if capability_id == "tables.list":
            tables = await asyncio.to_thread(self._list_tables)
            primitives: list[Primitive] = [
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:table:{t['table']}",
                    title=str(t["table"]),
                    metric="lakehouse_table_rows",
                    value=t.get("row_count", 0),
                    observed_at=now,
                    identifiers={"table": str(t["table"])},
                    labels=["local_lakehouse"],
                    dimensions={"columns": t.get("columns", [])},
                )
                for t in tables
            ]
            return AdapterResult(
                primitives=primitives,
                data={"count": len(tables), "tables": tables},
                source_urls=[],
                upstream_status=200,
            )

        if capability_id == "rows.query" and isinstance(options, LakehouseQueryInput):
            rows, source_uri = await asyncio.to_thread(self._query_table, options)
            primitives = []
            safe_rows: list[dict[str, JsonValue]] = []
            for idx, row in enumerate(rows):
                clean_row: dict[str, JsonValue] = {
                    k: (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
                    for k, v in row.items()
                }
                safe_rows.append(clean_row)
                first_str = next(
                    (str(v) for v in clean_row.values() if isinstance(v, str) and v.strip()),
                    f"{options.table} row {idx + 1}",
                )
                primitives.append(
                    Observation(
                        provider=self.provider_id,
                        id=f"{self.provider_id}:{options.table}:{idx}",
                        title=first_str[:120],
                        metric=f"table_{options.table}_row",
                        value=first_str[:120],
                        observed_at=now,
                        url=source_uri,
                        identifiers={"table": options.table},
                        labels=["statutory", "local_lakehouse", options.table],
                        dimensions=clean_row,
                    )
                )
            return AdapterResult(
                primitives=primitives,
                data={
                    "table": options.table,
                    "count": len(safe_rows),
                    "verification_tier": "statutory",
                    "rows": safe_rows,
                },
                source_urls=[source_uri],
                upstream_status=200,
            )

        raise UpstreamError(f"Unsupported capability: {capability_id}")
