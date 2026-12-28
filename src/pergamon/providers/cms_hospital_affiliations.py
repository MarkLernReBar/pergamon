"""Hospitals and other facilities where US clinicians work, from two tables of CMS.

The Centers for Medicare & Medicaid Services (CMS) publishes them in its Provider Data Catalog on
data.cms.gov:

- Facility Affiliation Data (``27ea-46a8``) has one row for each clinician and facility. It holds
  the Medicare number of the facility (CCN) and no name.
- Hospital General Information (``xubh-q36u``) holds the names and addresses of hospitals.

So a search by the name or state of a hospital reads the hospitals first.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Annotated, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import WantedName, fold
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

HOST = "data.cms.gov"
AFFILIATIONS_DATASET = "27ea-46a8"
HOSPITALS_DATASET = "xubh-q36u"
_API = f"https://{HOST}/provider-data/api/1/datastore/query"
_HOMEPAGE = f"https://{HOST}/provider-data/dataset/{AFFILIATIONS_DATASET}"
_HOSPITALS_PAGE = f"https://{HOST}/provider-data/dataset/{HOSPITALS_DATASET}"
_LICENSE = "U.S. Government public domain (CMS Provider Data Catalog)"
_ATTRIBUTION = "Centers for Medicare & Medicaid Services (CMS)"
_TIMEOUT_SECONDS = 60.0
_PAGE_ROWS = 500
# More IDs than this make an address the service refuses.
_IDS_PER_REQUEST = 60
_MOST_SHOWN_HOSPITALS = 50
_CCN = "facility_affiliations_certification_number"
_PARENT_CCN = "facility_type_certification_number"
_ORDER = ("provider_last_name", "provider_first_name", "npi", _CCN)
# Words that hospitals add, drop and swap. The others tell a hospital apart.
_GENERAL = frozenset(
    "HOSPITAL HOSPITALS HOSP MEDICAL MED CENTER CENTRE CTR HEALTH HEALTHCARE CARE SYSTEM SYSTEMS "
    "CLINIC REGIONAL CAMPUS THE OF AT".split()
)
_NOTE = (
    "Each row is one clinician at one facility, so a clinician with several hospitals has several "
    "rows. CMS takes them from Medicare claims. A row shows where a clinician treated Medicare "
    "patients. It does not prove privileges, employment or that the person still works there. A "
    "clinician without a row can still work at a hospital."
)

Row = dict[str, JsonValue]
Condition = tuple[str, str, str | list[str]]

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


def _format_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return _clean(raw)


Npi = Annotated[str, Field(pattern=r"^\d{10}$")]


class AffiliationSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    npi: Npi | None = Field(
        default=None, description="National Provider Identifier (NPI) of one clinician."
    )
    npis: list[Npi] | None = Field(
        default=None,
        min_length=1,
        max_length=_IDS_PER_REQUEST,
        description=(
            "NPIs of several clinicians, such as those of one group from cms-provider-metrics "
            "practice_clinicians.list."
        ),
    )
    last_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Last name of the clinician, or its start. Type marks, as in O'Brien.",
    )
    first_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="First name of the clinician, or its start. Needs another filter.",
    )
    facility_ccn: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6}$",
        description=(
            "Medicare number (CCN) of a hospital or other facility, such as 360180. It is used in "
            "place of hospital_name and state."
        ),
    )
    hospital_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Name of a hospital, such as Cleveland Clinic. Add the state to be exact.",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state of the hospital, as a code or a name, such as OH or Texas.",
    )
    facility_type: FacilityType | None = Field(
        default=None,
        description=(
            "Kind of facility. A search by hospital_name or state without an NPI covers only "
            "hospitals."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="Rows to skip, for paging.")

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

    @field_validator("hospital_name", "last_name", "first_name")
    @classmethod
    def _some_letters(cls, value: str | None) -> str | None:
        if value is not None and not re.search(r"[A-Z0-9]", fold(value)):
            raise ValueError("Use at least one letter of the name")
        return value

    @model_validator(mode="after")
    def _require_filter(self) -> AffiliationSearchInput:
        if not any(
            (
                self.npi,
                self.npis,
                self.last_name,
                self.facility_ccn,
                self.hospital_name,
                self.state,
            )
        ):
            raise ValueError(
                "Provide at least one of npi, npis, last_name, facility_ccn, hospital_name, or "
                "state"
            )
        return self

    def people(self) -> list[str]:
        return list(dict.fromkeys([*([self.npi] if self.npi else []), *(self.npis or [])]))


def _start_of(name: str) -> str:
    """O'BRIEN, O BRIEN and OBRIEN are one name, so any mark or none fits between its parts."""
    return "%".join(re.findall(r"[A-Z0-9]+", fold(name))) + "%"


def _telling(name: str) -> str:
    """The name without words such as Hospital and Medical Center, or the name if none is left."""
    words = [word for word in WantedName(name).words if word not in _GENERAL]
    return " ".join(words) or name


def _letters_of(name: str) -> str:
    """Letters of the longest telling word that the table holds however it writes the name.

    The table can write LUKE'S and O'CONNOR, so a last S and a first O or D stay out.
    """
    stem = WantedName(_telling(name)).stems(most=1)[0]
    if len(stem) > 4:
        stem = stem[1:] if stem[0] in "OD" else stem
        stem = stem.removesuffix("S")
    return stem


def _hospital_summary(ccn: str, row: Row) -> Row:
    summary: Row = {
        "facility_ccn": ccn,
        "hospital_name": _clean(row.get("facility_name")),
        "name_match": _clean(row.get("name_match")),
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
                "Find the hospitals and other facilities where a US clinician treats Medicare "
                "patients, or the clinicians of a hospital."
            ),
            homepage=_HOMEPAGE,
            license=_LICENSE,
            attribution=_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="affiliations.search",
                    summary=(
                        "Which hospitals is this doctor affiliated with, and which doctors work "
                        "at this hospital? Search by NPI, clinician name, hospital name, state or "
                        "Medicare number (CCN)."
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
        if capability_id != "affiliations.search" or not isinstance(
            options, AffiliationSearchInput
        ):
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        if options.people():
            return await self._of_people(options)
        return await self._of_places(options)

    # Reading CMS tables

    async def _read(
        self,
        dataset: str,
        conditions: list[Condition],
        order: tuple[str, ...],
        *,
        limit: int,
        offset: int = 0,
    ) -> tuple[list[Row], int, str]:
        params: dict[str, str | int | float | bool | None] = {"limit": limit, "offset": offset}
        for index, (column, operator, value) in enumerate(conditions):
            key = f"conditions[{index}]"
            params |= {f"{key}[property]": column, f"{key}[operator]": operator}
            if isinstance(value, list):
                params |= {f"{key}[value][{n}]": one for n, one in enumerate(value)}
            else:
                params[f"{key}[value]"] = value
        # Without an order two pages could repeat one row and lose another.
        for index, column in enumerate(order):
            params |= {f"sorts[{index}][property]": column, f"sorts[{index}][order]": "asc"}
        result = await self._http.get(
            f"{_API}/{dataset}/0",
            allowed_hosts=(HOST,),
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="CMS table")
        total = optional_int(payload.get("count"))
        if "results" not in payload or total is None:
            raise UpstreamError("CMS sent no table with a count of its rows")
        rows = [as_object(row) for row in as_list(payload["results"], context="CMS rows")]
        needed = ("npi", _CCN) if dataset == AFFILIATIONS_DATASET else ("facility_id",)
        if any(not _clean(row.get(column)) for row in rows for column in needed):
            raise UpstreamError("CMS sent rows without the columns that this search reads")
        return rows, total, result.url

    async def _read_all(
        self, dataset: str, conditions: list[Condition], order: tuple[str, ...]
    ) -> tuple[list[Row], list[str]]:
        rows, total, url = await self._read(dataset, conditions, order, limit=_PAGE_ROWS)
        urls = [url]
        while len(rows) < total:
            more, total, url = await self._read(
                dataset, conditions, order, limit=_PAGE_ROWS, offset=len(rows)
            )
            if not more:
                raise UpstreamError("CMS stopped before the end of its table")
            rows += more
            urls.append(url)
        return rows, urls

    async def _hospitals(
        self, name: str | None, state: str | None
    ) -> tuple[dict[str, Row], list[str]]:
        """Hospitals by CCN, the nearest name first."""
        conditions: list[Condition] = []
        if name:
            conditions.append(("facility_name", "like", f"%{_letters_of(name)}%"))
        if state:
            conditions.append(("state", "=", state))
        rows, urls = await self._read_all(HOSPITALS_DATASET, conditions, ("facility_id",))
        found = _named(rows, name) if name else rows
        return {_ccn(row, "facility_id"): row for row in found}, urls

    async def _places(self, rows: list[Row], known: dict[str, Row]) -> list[str]:
        """Add the hospitals of these rows. A unit counts to the hospital that it is part of."""
        numbers = {_ccn(row, column) for row in rows for column in (_CCN, _PARENT_CCN)}
        wanted = sorted(numbers - known.keys() - {""})
        urls: list[str] = []
        for start in range(0, len(wanted), _IDS_PER_REQUEST):
            part = wanted[start : start + _IDS_PER_REQUEST]
            found, more = await self._read_all(
                HOSPITALS_DATASET, [("facility_id", "in", part)], ("facility_id",)
            )
            known |= {_ccn(row, "facility_id"): row for row in found}
            urls += more
        return urls

    # Answering

    def _conditions(self, options: AffiliationSearchInput) -> list[Condition]:
        out: list[Condition] = []
        if options.facility_ccn:
            out.append((_CCN, "=", options.facility_ccn))
        if options.last_name:
            out.append(("provider_last_name", "like", _start_of(options.last_name)))
        if options.first_name:
            out.append(("provider_first_name", "like", _start_of(options.first_name)))
        if options.facility_type:
            out.append(("facility_type", "=", options.facility_type))
        return out

    async def _of_people(self, options: AffiliationSearchInput) -> AdapterResult:
        """Every row of the asked clinicians, so that their hospitals can be filtered here."""
        people = options.people()
        conditions = self._conditions(options)
        conditions.append(("npi", "=", people[0]) if len(people) == 1 else ("npi", "in", people))
        rows, urls = await self._read_all(AFFILIATIONS_DATASET, conditions, _ORDER)
        hospitals: dict[str, Row] = {}
        urls += await self._places(rows, hospitals)
        notes = [_NOTE]
        listed = {str(row["npi"]) for row in rows}
        if not options.facility_ccn and (options.state or options.hospital_name):
            fits = [
                row
                for row in hospitals.values()
                if not options.state or _clean(row.get("state")) == options.state
            ]
            if options.hospital_name:
                fits = _named(fits, options.hospital_name)
            kept = {_ccn(row, "facility_id") for row in fits}
            placed = [(row, _hospital_of(row, hospitals)) for row in rows]
            unknown = sum(ccn is None for _, ccn in placed)
            rows = [row for row, ccn in placed if ccn in kept]
            if unknown:
                notes.append(
                    "Rows left out because the hospital file does not hold the facility, so its "
                    f"name and state are unknown: {unknown:,}."
                )
        hospitals = {ccn: hospitals[ccn] for row in rows if (ccn := _hospital_of(row, hospitals))}
        pairs = {(str(row["npi"]), _hospital_of(row, hospitals)) for row in rows}
        clinicians = Counter(ccn for _, ccn in pairs if ccn)
        hospitals = {ccn: hospitals[ccn] for ccn, _ in clinicians.most_common()}
        window = rows[options.offset : options.offset + options.limit]
        extra: Row = {}
        if missing := [npi for npi in people if npi not in listed]:
            extra["npis_without_a_row"] = [*missing]
        return self._answer(
            options, window, hospitals, urls, notes, len(rows), extra=extra, clinicians=clinicians
        )

    async def _of_places(self, options: AffiliationSearchInput) -> AdapterResult:
        hospitals: dict[str, Row] = {}
        urls: list[str] = []
        notes = [_NOTE]
        groups: list[list[str]] = [[]]
        by_hospital = bool(options.hospital_name or options.state)
        if options.facility_ccn and by_hospital:
            notes.append("facility_ccn names one facility, so hospital_name and state were unused.")
        elif by_hospital:
            if options.facility_type not in (None, "Hospital"):
                raise InvalidOptions(
                    "hospital_name and state find only facility_type Hospital. For another kind "
                    "give its facility_ccn, which cms-provider-metrics facilities.search returns"
                )
            hospitals, urls = await self._hospitals(options.hospital_name, options.state)
            ccns = [*hospitals]
            groups = [
                ccns[start : start + _IDS_PER_REQUEST]
                for start in range(0, len(ccns), _IDS_PER_REQUEST)
            ]
            if not hospitals:
                notes.insert(
                    0,
                    "The hospital file of CMS holds no hospital with this name or state. It lists "
                    "hospitals that take part in Medicare.",
                )
            elif any(row.get("name_match") == "general_words_differ" for row in hospitals.values()):
                notes.insert(
                    0,
                    "No hospital holds every word of this name. These share its telling words, so "
                    "check matched_hospitals.",
                )
        window: list[Row] = []
        before = 0
        whole = True
        for index, ccns in enumerate(groups):
            conditions = self._conditions(options)
            if ccns:
                conditions.append((_CCN, "in", ccns))
            rows, count, url = await self._read(
                AFFILIATIONS_DATASET,
                conditions,
                _ORDER,
                limit=options.limit - len(window),
                offset=max(0, options.offset - before),
            )
            window += rows
            before += count
            urls.append(url)
            if len(window) >= options.limit:
                whole = index == len(groups) - 1
                break
        if not whole:
            notes.append(
                "The total is not counted, because this state has more hospitals than one request "
                "can name. Read on with next_cursor as offset."
            )
        named = len(hospitals)
        shown = dict(hospitals)
        urls += await self._places(window, shown)
        if not by_hospital or options.facility_ccn:
            hospitals = {ccn: shown[ccn] for row in window if (ccn := _hospital_of(row, shown))}
            named = len(hospitals)
        return self._answer(
            options,
            window,
            shown,
            urls,
            notes,
            before if whole else None,
            matched=hospitals,
            extra={"matched_hospital_count": named} if by_hospital else {},
        )

    def _answer(
        self,
        options: AffiliationSearchInput,
        window: list[Row],
        hospitals: dict[str, Row],
        urls: list[str],
        notes: list[str],
        total: int | None,
        *,
        extra: Row,
        matched: dict[str, Row] | None = None,
        clinicians: Counter[str] | None = None,
    ) -> AdapterResult:
        end = options.offset + len(window)
        more = bool(window) and (total is None or end < total)
        if not window and not options.offset:
            notes.insert(0, "No row fits. That does not show that the clinician has no hospital.")
        records = [_record(row, hospitals) for row in window]
        places: list[JsonValue] = []
        for ccn, row in [*(hospitals if matched is None else matched).items()][
            :_MOST_SHOWN_HOSPITALS
        ]:
            place = _hospital_summary(ccn, row)
            if clinicians is not None:
                place["clinicians_in_this_search"] = clinicians[ccn]
            places.append(place)
        return AdapterResult(
            data={
                "affiliations": cast(JsonValue, records),
                "matched_hospitals": places,
                **extra,
                "count": len(records),
                "total": total,
                "note": " ".join(notes),
            },
            source_urls=list(dict.fromkeys(urls)),
            page=Page(next_cursor=str(end) if more else None, total=total),
            primitives=self._items(records, hospitals),
            license=_LICENSE,
            attribution=_ATTRIBUTION,
        )

    def _items(self, records: list[Row], hospitals: dict[str, Row]) -> list[Primitive]:
        items: dict[str, Primitive] = {}
        for record in records:
            npi, ccn, kind = (str(record.get(k)) for k in ("npi", "facility_ccn", "facility_type"))
            name = str(record["clinician_name"])
            hospital = record.get("hospital_name")
            identifiers = {"npi": npi}
            if "ind_pac_id" in record:
                identifiers["cms_pac_id"] = str(record["ind_pac_id"])
            key = f"{self.provider_id}:clinician:{npi}:{ccn}"
            if kind != "Hospital":  # A unit can share the number of the hospital it is part of.
                key += f":{kind.replace(' ', '-').lower()}"
            items[key] = Person(
                id=key,
                provider=self.provider_id,
                title=name,
                name=name,
                affiliations=[str(hospital or f"{kind} {ccn}")],
                summary=(
                    f"Treated Medicare patients at {hospital or 'a facility'} ({kind}, Medicare "
                    f"number {ccn})."
                ),
                url=_HOMEPAGE,
                identifiers=identifiers,
                attributes=record,
            )
        for ccn in dict.fromkeys(str(record.get("hospital_ccn")) for record in records):
            if ccn not in hospitals:
                continue
            facts = _hospital_summary(ccn, hospitals[ccn])
            title = str(facts.get("hospital_name") or f"Hospital {ccn}")
            place = ", ".join(str(facts[key]) for key in ("city", "state") if key in facts)
            key = f"{self.provider_id}:hospital:{ccn}"
            items[key] = Organization(
                id=key,
                provider=self.provider_id,
                title=title,
                name=title,
                industry="Healthcare",
                location=place or None,
                url=_HOSPITALS_PAGE,
                summary=f"Hospital in {place or 'an unnamed place'}. Medicare number {ccn}.",
                identifiers={"cms_ccn": ccn},
                attributes=facts,
            )
        return [*items.values()]


def _ccn(row: Row, column: str) -> str:
    return (_clean(row.get(column)) or "").upper()


def _hospital_of(row: Row, hospitals: dict[str, Row]) -> str | None:
    """The hospital of a row, or the hospital that its unit is part of."""
    return next(
        (ccn for column in (_CCN, _PARENT_CCN) if (ccn := _ccn(row, column)) in hospitals), None
    )


def _named(rows: list[Row], name: str) -> list[Row]:
    """The hospitals that hold every word, or else those that hold the telling words."""
    wanted = WantedName(name)
    ranked = [(wanted.rank(_clean(row.get("facility_name")) or ""), row) for row in rows]
    found = [
        (rank, row | {"name_match": wanted.label(_clean(row.get("facility_name")))})
        for rank, row in ranked
        if rank is not None
    ]
    if not found and (telling := _telling(name)) != name:
        core = WantedName(telling)
        found = [
            (rank, row | {"name_match": "general_words_differ"})
            for row in rows
            if (rank := core.rank(_clean(row.get("facility_name")) or "")) is not None
        ]
    found.sort(key=lambda pair: (pair[0], str(pair[1].get("facility_name"))))
    return [row for _, row in found]


def _record(row: Row, hospitals: dict[str, Row]) -> Row:
    first, middle, last, suffix = (
        _clean(row.get(column))
        for column in ("provider_first_name", "provider_middle_name", "provider_last_name", "suff")
    )
    npi = _clean(row.get("npi"))
    ccn = _hospital_of(row, hospitals)
    record: Row = {
        "npi": npi,
        "ind_pac_id": _clean(row.get("ind_pac_id")),
        "clinician_name": " ".join(part for part in (first, middle, last, suffix) if part)
        or f"Clinician {npi}",
        "first_name": first,
        "last_name": last,
        "facility_type": _clean(row.get("facility_type")),
        "facility_ccn": _ccn(row, _CCN),
        "parent_facility_ccn": _ccn(row, _PARENT_CCN) or None,
        "hospital_ccn": ccn,
    }
    if ccn:
        place = _hospital_summary(ccn, hospitals[ccn])
        record |= {
            name: place.get(key)
            for name, key in (
                ("hospital_name", "hospital_name"),
                ("hospital_address", "address"),
                ("hospital_city", "city"),
                ("hospital_state", "state"),
                ("hospital_zip", "zip_code"),
                ("hospital_phone", "phone"),
                ("hospital_type", "hospital_type"),
            )
        }
    return {key: value for key, value in record.items() if value is not None}


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CmsHospitalAffiliationsAdapter(http)]
