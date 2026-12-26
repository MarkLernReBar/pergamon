"""US clinician-to-hospital affiliations from CMS Doctors & Clinicians Facility Affiliation Data.

Reads the Centers for Medicare & Medicaid Services (CMS) Provider Data Catalog DKAN JSON API
on ``data.cms.gov`` with zero API keys:

- Facility Affiliation Data (``27ea-46a8``, ~2.3M rows): links clinician NPIs to hospital and
  facility CMS Certification Numbers (CCNs).
- Hospital General Information (``xubh-q36u``): resolves hospital names, addresses, cities,
  states, types, and phone numbers for CCNs and powers ``hospital_name`` search.

All filtering happens server-side on CMS's datastore API, keeping memory use minimal and
responses fast. Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import re
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

HOST = "data.cms.gov"
_ALLOWED_HOSTS = (HOST,)
AFFILIATIONS_DATASET = "27ea-46a8"
HOSPITALS_DATASET = "xubh-q36u"
_AFFILIATIONS_URL = f"https://{HOST}/provider-data/api/1/datastore/query/{AFFILIATIONS_DATASET}/0"
_HOSPITALS_URL = f"https://{HOST}/provider-data/api/1/datastore/query/{HOSPITALS_DATASET}/0"
_HOMEPAGE = f"https://{HOST}/provider-data/dataset/{AFFILIATIONS_DATASET}"
_TIMEOUT_SECONDS = 30.0
_MAX_RESOLVED_HOSPITALS = 15

FacilityType = Literal[
    "Hospital",
    "Nursing home",
    "Inpatient rehabilitation facility",
    "Home health agency",
    "Hospice",
    "Long-term care hospital",
    "Dialysis facility",
]

_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_VALID_STATES = STATE_CODES | frozenset(_TERRITORIES.values())


def _normalize_state(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    code = US_STATES.get(cleaned) or _TERRITORIES.get(cleaned) or cleaned.replace(" ", "").upper()
    return code if code in _VALID_STATES else None


def _clean(value: object) -> str | None:
    text = " ".join(str(value or "").split())
    return text or None


def _strip_like(value: str) -> str:
    return value.replace("%", "").replace("_", " ").strip()


def _format_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return _clean(raw)


class AffiliationSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    npi: str | None = Field(
        default=None,
        pattern=r"^\d{10}$",
        description="10-digit National Provider Identifier (NPI) of a clinician.",
    )
    last_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Clinician last name (exact or prefix match, e.g. 'SMITH').",
    )
    first_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="Optional clinician first name (used alongside last_name or hospital filters).",
    )
    facility_ccn: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6}$",
        description=(
            "6-character CMS Certification Number (CCN) of a hospital or facility "
            "(for example, '360180' for Cleveland Clinic)."
        ),
    )
    hospital_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Hospital name substring (for example, 'Cleveland Clinic' or 'Mayo Clinic'). "
            "Resolves matching hospitals via CMS Hospital General Information first."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description=(
            "Two-letter US state code or full name (for example, 'OH' or 'Texas'). "
            "Filters hospitals when searching by hospital_name or state."
        ),
    )
    facility_type: FacilityType | None = Field(
        default=None,
        description="Optional CMS facility category (such as 'Hospital' or 'Nursing home').",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum affiliation rows to return.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="Affiliation rows to skip for paging.",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if not code:
            raise ValueError(f"Unknown US state or territory: {value!r}")
        return code

    @field_validator("facility_ccn")
    @classmethod
    def _upper_ccn(cls, value: str | None) -> str | None:
        return value.upper() if value else None

    @model_validator(mode="after")
    def _require_filter(self) -> AffiliationSearchInput:
        if not any((self.npi, self.last_name, self.facility_ccn, self.hospital_name, self.state)):
            raise ValueError(
                "Provide at least one of npi, last_name, facility_ccn, hospital_name, or state"
            )
        return self


def _condition_params(
    conditions: list[tuple[str, str | list[str], str]],
    *,
    limit: int,
    offset: int = 0,
    count: bool = True,
) -> dict[str, str | int | float | bool | None]:
    params: dict[str, str | int | float | bool | None] = {
        "limit": limit,
        "offset": offset,
        "count": "true" if count else "false",
    }
    for index, (prop, value, operator) in enumerate(conditions):
        params[f"conditions[{index}][property]"] = prop
        params[f"conditions[{index}][operator]"] = operator
        if isinstance(value, list):
            for val_idx, item in enumerate(value):
                params[f"conditions[{index}][value][{val_idx}]"] = item
        else:
            params[f"conditions[{index}][value]"] = value
    return params


def _parse_datastore_payload(
    raw: JsonValue, *, context: str
) -> tuple[list[dict[str, JsonValue]], int | None]:
    payload = as_object(raw, context=context)
    if "results" not in payload:
        raise UpstreamError(f"{context} did not include a results list")
    rows_raw = as_list(payload.get("results"), context=f"{context} results")
    rows = [as_object(item, context=f"{context} row") for item in rows_raw]
    total = optional_int(payload.get("count"))
    return rows, total


class CmsHospitalAffiliationsAdapter(SourceAdapter):
    provider_id = "cms-hospital-affiliations"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Hospital & Clinician Affiliations",
            description=(
                "Find which hospitals and Medicare-certified facilities a doctor, surgeon, or "
                "clinician is affiliated with, or list clinicians affiliated with a hospital, "
                "from the CMS Doctors & Clinicians Facility Affiliation catalog."
            ),
            homepage=_HOMEPAGE,
            license="U.S. Government public domain (CMS Provider Data Catalog)",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
            capabilities=(
                CapabilityDescriptor(
                    id="affiliations.search",
                    summary=(
                        "Look up hospital and facility affiliations by clinician NPI, clinician "
                        "name, hospital name, state, or CMS Certification Number (CCN)."
                    ),
                    input_model=AffiliationSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"affiliations.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "affiliations.search" and isinstance(options, AffiliationSearchInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query_datastore(
        self,
        url: str,
        conditions: list[tuple[str, str | list[str], str]],
        *,
        limit: int,
        offset: int = 0,
        count: bool = True,
        context: str,
    ) -> tuple[list[dict[str, JsonValue]], int | None, str]:
        result = await self._http.get(
            url,
            allowed_hosts=_ALLOWED_HOSTS,
            params=_condition_params(conditions, limit=limit, offset=offset, count=count),
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        rows, total = _parse_datastore_payload(result.json(), context=context)
        return rows, total, result.url

    async def _resolve_hospitals(
        self, *, hospital_name: str | None, state: str | None
    ) -> tuple[dict[str, dict[str, JsonValue]], list[str]]:
        conditions: list[tuple[str, str | list[str], str]] = []
        if hospital_name:
            needle = _strip_like(hospital_name).upper()
            conditions.append(("facility_name", f"%{needle}%", "LIKE"))
        if state:
            conditions.append(("state", state, "="))
        rows, _, url = await self._query_datastore(
            _HOSPITALS_URL,
            conditions,
            limit=_MAX_RESOLVED_HOSPITALS,
            count=False,
            context="CMS Hospital General Information",
        )
        by_ccn: dict[str, dict[str, JsonValue]] = {}
        for row in rows:
            ccn = _clean(row.get("facility_id"))
            if ccn:
                by_ccn[ccn.upper()] = row
        return by_ccn, [url]

    async def _lookup_hospitals_by_ccn(
        self, ccns: list[str]
    ) -> tuple[dict[str, dict[str, JsonValue]], list[str]]:
        unique = sorted({ccn.upper() for ccn in ccns if ccn})[:50]
        if not unique:
            return {}, []
        rows, _, url = await self._query_datastore(
            _HOSPITALS_URL,
            [("facility_id", unique, "IN")],
            limit=len(unique),
            count=False,
            context="CMS Hospital General Information",
        )
        by_ccn: dict[str, dict[str, JsonValue]] = {}
        for row in rows:
            ccn = _clean(row.get("facility_id"))
            if ccn:
                by_ccn[ccn.upper()] = row
        return by_ccn, [url]

    async def _search(self, options: AffiliationSearchInput) -> AdapterResult:
        source_urls: list[str] = []
        hospitals: dict[str, dict[str, JsonValue]] = {}
        conditions: list[tuple[str, str | list[str], str]] = []

        if options.facility_ccn:
            conditions.append(
                ("facility_affiliations_certification_number", options.facility_ccn, "=")
            )
        elif options.hospital_name or (options.state and not options.npi and not options.last_name):
            hospitals, hosp_urls = await self._resolve_hospitals(
                hospital_name=options.hospital_name,
                state=options.state,
            )
            source_urls.extend(hosp_urls)
            if not hospitals:
                return AdapterResult(
                    data={
                        "affiliations": [],
                        "matched_hospitals": [],
                        "count": 0,
                        "total": 0,
                        "note": (
                            "No Medicare-certified hospital matched the hospital_name or state "
                            "filter in CMS Hospital General Information."
                        ),
                    },
                    source_urls=source_urls,
                    page=Page(next_cursor=None, total=0),
                    primitives=[],
                    license="U.S. Government public domain (CMS Provider Data Catalog)",
                    attribution="Centers for Medicare & Medicaid Services (CMS)",
                )
            conditions.append(
                ("facility_affiliations_certification_number", sorted(hospitals), "IN")
            )
        elif options.state and (options.npi or options.last_name):
            hospitals, hosp_urls = await self._resolve_hospitals(
                hospital_name=None, state=options.state
            )
            source_urls.extend(hosp_urls)
            if hospitals:
                conditions.append(
                    ("facility_affiliations_certification_number", sorted(hospitals), "IN")
                )

        if options.npi:
            conditions.append(("npi", options.npi, "="))
        if options.last_name:
            needle = _strip_like(options.last_name).upper()
            conditions.append(("provider_last_name", f"{needle}%", "LIKE"))
        if options.first_name:
            needle = _strip_like(options.first_name).upper()
            conditions.append(("provider_first_name", f"{needle}%", "LIKE"))
        if options.facility_type:
            conditions.append(("facility_type", options.facility_type, "="))

        rows, total, affil_url = await self._query_datastore(
            _AFFILIATIONS_URL,
            conditions,
            limit=options.limit,
            offset=options.offset,
            count=True,
            context="CMS Facility Affiliation Data",
        )
        source_urls.append(affil_url)

        missing_ccns = [
            ccn
            for row in rows
            if (ccn := _clean(row.get("facility_affiliations_certification_number")))
            and ccn.upper() not in hospitals
        ]
        if missing_ccns:
            extra_hospitals, extra_urls = await self._lookup_hospitals_by_ccn(missing_ccns)
            hospitals.update(extra_hospitals)
            source_urls.extend(extra_urls)

        records, primitives = await asyncio.to_thread(
            _build_records, self.provider_id, rows, hospitals
        )
        effective_total = total if total is not None else options.offset + len(records)
        end = options.offset + len(records)
        next_cursor = str(end) if end < effective_total else None

        matched_hospitals = [
            _hospital_summary(ccn, hospitals[ccn]) for ccn in sorted(hospitals)
        ]

        return AdapterResult(
            data={
                "affiliations": cast(JsonValue, records),
                "matched_hospitals": cast(JsonValue, matched_hospitals),
                "count": len(records),
                "total": effective_total,
                "note": (
                    "Affiliations come from CMS Doctors & Clinicians Facility Affiliation Data "
                    "(dataset 27ea-46a8), based on Medicare fee-for-service claims and enrollment. "
                    "Clinicians who do not bill Medicare or have fewer claims at a hospital may "
                    "not appear."
                ),
            },
            source_urls=list(dict.fromkeys(source_urls)),
            page=Page(next_cursor=next_cursor, total=effective_total),
            primitives=primitives,
            license="U.S. Government public domain (CMS Provider Data Catalog)",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
        )


def _hospital_summary(ccn: str, row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    summary: dict[str, JsonValue] = {
        "facility_ccn": ccn,
        "hospital_name": _clean(row.get("facility_name")),
        "address": _clean(row.get("address")),
        "city": _clean(row.get("citytown")),
        "state": _clean(row.get("state")),
        "zip_code": _clean(row.get("zip_code")),
        "phone": _format_phone(_clean(row.get("telephone_number"))),
        "hospital_type": _clean(row.get("hospital_type")),
        "ownership": _clean(row.get("hospital_ownership")),
        "overall_rating": _clean(row.get("hospital_overall_rating")),
    }
    return {k: v for k, v in summary.items() if v is not None}


def _build_records(
    provider_id: str,
    rows: list[dict[str, JsonValue]],
    hospitals: dict[str, dict[str, JsonValue]],
) -> tuple[list[dict[str, JsonValue]], list[Primitive]]:
    records: list[dict[str, JsonValue]] = []
    primitives: list[Primitive] = []
    seen_hospitals: set[str] = set()

    for idx, row in enumerate(rows):
        npi = _clean(row.get("npi"))
        pac_id = _clean(row.get("ind_pac_id"))
        first = _clean(row.get("provider_first_name"))
        middle = _clean(row.get("provider_middle_name"))
        last = _clean(row.get("provider_last_name"))
        suffix = _clean(row.get("suff"))
        full_name = " ".join(part for part in (first, middle, last, suffix) if part) or (
            f"Clinician {npi}" if npi else f"Clinician #{idx + 1}"
        )
        facility_type = _clean(row.get("facility_type"))
        ccn = (_clean(row.get("facility_affiliations_certification_number")) or "").upper() or None
        sub_ccn = _clean(row.get("facility_type_certification_number"))
        hosp = hospitals.get(ccn) if ccn else None

        record: dict[str, JsonValue] = {
            "npi": npi,
            "ind_pac_id": pac_id,
            "clinician_name": full_name,
            "first_name": first,
            "last_name": last,
            "facility_type": facility_type,
            "facility_ccn": ccn,
            "parent_facility_ccn": sub_ccn,
        }
        if hosp is not None:
            record.update(
                {
                    "hospital_name": _clean(hosp.get("facility_name")),
                    "hospital_address": _clean(hosp.get("address")),
                    "hospital_city": _clean(hosp.get("citytown")),
                    "hospital_state": _clean(hosp.get("state")),
                    "hospital_zip": _clean(hosp.get("zip_code")),
                    "hospital_phone": _format_phone(_clean(hosp.get("telephone_number"))),
                    "hospital_type": _clean(hosp.get("hospital_type")),
                }
            )
        cleaned_record: dict[str, JsonValue] = {
            k: v for k, v in record.items() if v is not None
        }
        records.append(cleaned_record)

        identifiers: dict[str, str] = {}
        if npi:
            identifiers["npi"] = npi
        if pac_id:
            identifiers["cms_pac_id"] = pac_id
        hosp_label = cleaned_record.get("hospital_name") or ccn or facility_type or "facility"
        primitives.append(
            Person(
                id=f"{provider_id}:clinician:{npi or idx}:{ccn or 'none'}",
                provider=provider_id,
                title=full_name,
                name=full_name,
                organization=str(cleaned_record.get("hospital_name"))
                if cleaned_record.get("hospital_name")
                else None,
                role=f"Affiliated clinician ({facility_type or 'Facility'})",
                summary=f"{full_name} affiliated with {hosp_label} (CCN {ccn or 'N/A'}).",
                url=_HOMEPAGE,
                identifiers=identifiers,
                attributes=cleaned_record,
            )
        )

        if ccn and hosp is not None and ccn not in seen_hospitals:
            seen_hospitals.add(ccn)
            h_summary = _hospital_summary(ccn, hosp)
            h_name = str(h_summary.get("hospital_name") or f"CMS Facility {ccn}")
            primitives.append(
                Organization(
                    id=f"{provider_id}:hospital:{ccn}",
                    provider=provider_id,
                    title=h_name,
                    name=h_name,
                    industry="Healthcare",
                    url=f"https://{HOST}/provider-data/dataset/{HOSPITALS_DATASET}",
                    summary=f"Medicare-certified hospital (CCN {ccn}) in "
                    f"{h_summary.get('city') or ''}, {h_summary.get('state') or ''}.",
                    identifiers={"cms_ccn": ccn},
                    attributes=h_summary,
                )
            )

    return records, primitives


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CmsHospitalAffiliationsAdapter(http)]
