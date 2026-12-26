"""USDA FSIS inspected meat/poultry/egg plants and openFDA food enforcement actions.

Reads the official USDA Food Safety and Inspection Service (FSIS) Meat, Poultry, and Egg
Product Inspection (MPI) Directory CSV (zero API key, ~7,200+ federally inspected facilities)
and optionally cross-checks the zero-key openFDA Food Enforcement API for recall notices.

Personal email fields are never requested or returned.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.utils import as_list, as_object

FSIS_HOST = "www.fsis.usda.gov"
OPENFDA_HOST = "api.fda.gov"
_ALLOWED_HOSTS = (FSIS_HOST, OPENFDA_HOST)

FSIS_MPI_CSV_URL = (
    "https://www.fsis.usda.gov/sites/default/files/media_file/documents/"
    "MPI_Directory_by_Establishment_Name.csv"
)
OPENFDA_FOOD_ENFORCEMENT_URL = "https://api.fda.gov/food/enforcement.json"

_CACHE_TTL_SECONDS = 86_400.0
_TIMEOUT_SECONDS = 30.0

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


def _iso_date(raw: str | None) -> str | None:
    text = _clean(raw)
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if match:
        return f"{match.group(3)}-{int(match.group(1)):02d}-{int(match.group(2)):02d}"
    return text


def _split_semicolon(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(";") if part.strip())


@dataclass(frozen=True, slots=True)
class _FsisPlant:
    establishment_id: str
    establishment_number: str
    company: str
    search_blob: str
    dbas: tuple[str, ...]
    street: str | None
    city: str | None
    state: str | None
    zip_code: str | None
    phone: str | None
    grant_date: str | None
    activities: tuple[str, ...]
    size: str | None
    county: str | None


class FoodPlantSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Company, plant, or DBA name substring (for example, 'Tyson' or 'Cargill').",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional US state or territory (two-letter code or full name, such as 'NE').",
    )
    activity: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Optional FSIS activity substring (for example, 'Meat Slaughter' or 'Poultry')."
        ),
    )
    include_recalls: bool = Field(
        default=True,
        description=(
            "When company_name is provided, also query openFDA Food Enforcement for matching "
            "FDA food recall notices."
        ),
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum matching establishments to return (1 to 50).",
    )

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if not code:
            raise ValueError("Use a valid US state or territory, such as NE or Nebraska.")
        return code

    @model_validator(mode="after")
    def _require_filter(self) -> FoodPlantSearchInput:
        if not self.company_name and not self.state:
            raise ValueError("Provide at least one of company_name or state.")
        return self


def _parse_fsis_csv(content: bytes) -> tuple[_FsisPlant, ...]:
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = set(reader.fieldnames or ())
    required = {"establishment_number", "establishment_name", "state"}
    if not required <= fields:
        raise UpstreamError("USDA FSIS directory CSV did not contain expected columns.")
    plants: list[_FsisPlant] = []
    for row in reader:
        est_num = _clean(row.get("establishment_number"))
        name = _clean(row.get("establishment_name"))
        if not est_num or not name:
            continue
        dbas = _split_semicolon(row.get("dbas"))
        activities = _split_semicolon(row.get("activities"))
        state = _clean(row.get("state"))
        if state:
            state = state.upper()[:2]
        blob = " ".join([name, *dbas, est_num]).casefold()
        plants.append(
            _FsisPlant(
                establishment_id=_clean(row.get("establishment_id")) or est_num,
                establishment_number=est_num,
                company=name,
                search_blob=blob,
                dbas=dbas,
                street=_clean(row.get("street")),
                city=_clean(row.get("city")),
                state=state,
                zip_code=_clean(row.get("zip")),
                phone=_clean(row.get("phone")),
                grant_date=_iso_date(row.get("grant_date")),
                activities=activities,
                size=_clean(row.get("size")),
                county=_clean(row.get("county")),
            )
        )
    if not plants:
        raise UpstreamError("USDA FSIS directory CSV returned zero readable establishments.")
    return tuple(plants)


def _fda_query_escape(value: str) -> str:
    return re.sub(r'["\\]', " ", value).strip()


class FoodPlantInspectionsAdapter(SourceAdapter):
    """Search USDA FSIS federally inspected plants and openFDA food enforcement recalls."""

    provider_id = "food-plant-inspections"
    discovery_hosts = _ALLOWED_HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USDA FSIS & FDA Food Plant Inspections",
            description=(
                "Search federally inspected US meat, poultry, and egg establishments from the "
                "USDA FSIS MPI Directory alongside openFDA food enforcement recall records."
            ),
            homepage=(
                "https://www.fsis.usda.gov/inspection/establishments/"
                "meat-poultry-and-egg-product-inspection-directory"
            ),
            license="U.S. Government public-domain open data (USDA FSIS & FDA openFDA).",
            attribution="USDA Food Safety and Inspection Service (FSIS) & U.S. FDA openFDA",
            capabilities=(
                CapabilityDescriptor(
                    id="establishments.search",
                    input_model=FoodPlantSearchInput,
                    summary=(
                        "Search USDA FSIS federally inspected meat, poultry, and egg plants by "
                        "establishment name, state, or activity, with openFDA food recalls."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"establishments.search"}

    async def _load_plants(self) -> tuple[_FsisPlant, ...]:
        async def _build() -> tuple[_FsisPlant, ...]:
            result = await self.http.get(
                FSIS_MPI_CSV_URL,
                allowed_hosts=_ALLOWED_HOSTS,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(result, provider=self.provider_id)
            return await asyncio.to_thread(_parse_fsis_csv, result.content)

        return await self._memory.remember("fsis-mpi-directory", _build)

    async def _fetch_fda_recalls(
        self, company_name: str, state: str | None, limit: int
    ) -> tuple[list[dict[str, JsonValue]], str | None]:
        safe_name = _fda_query_escape(company_name)
        terms = [f'recalling_firm:"{safe_name}"']
        if state:
            terms.append(f'state:"{state}"')
        params: dict[str, str | int] = {
            "search": " AND ".join(terms),
            "limit": min(limit, 25),
        }
        result = await self.http.get(
            OPENFDA_FOOD_ENFORCEMENT_URL,
            params=params,
            allowed_hosts=_ALLOWED_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        if result.status_code == 404:
            return [], None
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json())
        raw_results = as_list(payload.get("results"))
        if "results" not in payload and "meta" not in payload:
            raise UpstreamError("openFDA food enforcement returned an unreadable payload.")
        recalls: list[dict[str, JsonValue]] = []
        for raw in raw_results:
            row = as_object(raw)
            firm = _clean(row.get("recalling_firm"))
            if not firm:
                continue
            recalls.append(
                {
                    "recall_number": _clean(row.get("recall_number")),
                    "company": firm,
                    "city": _clean(row.get("city")),
                    "state": (_clean(row.get("state")) or "").upper()[:2] or None,
                    "classification": _clean(row.get("classification")),
                    "status": _clean(row.get("status")),
                    "report_date": _iso_date(_clean(row.get("report_date"))),
                    "recall_reason": _clean(row.get("reason_for_recall")),
                    "product_description": _clean(row.get("product_description")),
                    "source_url": result.url,
                }
            )
        return recalls, result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "establishments.search" or not isinstance(
            options, FoodPlantSearchInput
        ):
            raise UpstreamError("Expected establishments.search with FoodPlantSearchInput.")

        plants = await self._load_plants()
        recalls: list[dict[str, JsonValue]] = []
        source_urls = [FSIS_MPI_CSV_URL]
        recall_warning: str | None = None

        if options.company_name and options.include_recalls:
            try:
                recalls, fda_url = await self._fetch_fda_recalls(
                    options.company_name, options.state, options.limit
                )
                if fda_url:
                    source_urls.append(fda_url)
            except UpstreamError as exc:
                recall_warning = f"openFDA food enforcement check unavailable: {exc.message}"

        needle = options.company_name.casefold() if options.company_name else None
        act_needle = options.activity.casefold() if options.activity else None

        matched: list[_FsisPlant] = []
        for plant in plants:
            if options.state and plant.state != options.state:
                continue
            if needle and needle not in plant.search_blob:
                continue
            if act_needle and not any(act_needle in a.casefold() for a in plant.activities):
                continue
            matched.append(plant)

        total_matches = len(matched)
        selected = matched[: options.limit]

        # Map latest FDA recall reason by state (and global fallback) for matching firms.
        recall_by_state: dict[str, str] = {}
        fallback_reason: str | None = None
        for rec in recalls:
            reason = rec.get("recall_reason")
            if isinstance(reason, str) and reason:
                if fallback_reason is None:
                    fallback_reason = reason
                rec_st = rec.get("state")
                if isinstance(rec_st, str) and rec_st and rec_st not in recall_by_state:
                    recall_by_state[rec_st] = reason

        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for plant in selected:
            reason = (
                recall_by_state.get(plant.state or "")
                or (fallback_reason if options.company_name else None)
            )
            hq = ", ".join(part for part in (plant.city, plant.state, plant.zip_code) if part)
            records.append(
                {
                    "establishment_number": plant.establishment_number,
                    "company": plant.company,
                    "dbas": list(plant.dbas),
                    "street": plant.street,
                    "city": plant.city,
                    "state": plant.state,
                    "zip": plant.zip_code,
                    "phone": plant.phone,
                    "activities": list(plant.activities),
                    "grant_date": plant.grant_date,
                    "size": plant.size,
                    "recall_reason": reason,
                    "source_url": FSIS_MPI_CSV_URL,
                }
            )
            primitives.append(
                Organization(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{plant.establishment_number}",
                    title=f"{plant.company} ({plant.establishment_number})",
                    name=plant.company,
                    headquarters=hq or None,
                    url=FSIS_MPI_CSV_URL,
                    identifiers={
                        "fsis_establishment_number": plant.establishment_number,
                        "fsis_establishment_id": plant.establishment_id,
                    },
                    labels=["statutory", "usda_fsis", "food_plant"],
                    attributes={
                        "activities": list(plant.activities),
                        "grant_date": plant.grant_date,
                        "size": plant.size,
                        "phone": plant.phone,
                        "dbas": list(plant.dbas),
                        "recall_reason": reason,
                    },
                )
            )

        for idx, rec in enumerate(recalls[: options.limit]):
            rec_num = str(rec.get("recall_number") or idx)
            firm = str(rec.get("company") or "Unknown firm")
            rep_date = rec.get("report_date")
            observed: datetime | None = None
            if isinstance(rep_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rep_date):
                try:
                    observed = datetime.strptime(rep_date, "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError:
                    observed = None
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:fda-recall:{rec_num}",
                    title=f"{firm} — FDA food recall {rec_num}",
                    metric="fda_food_enforcement",
                    value=rec.get("classification") or rec.get("status") or "Recall",
                    observed_at=observed,
                    url=str(rec.get("source_url") or OPENFDA_FOOD_ENFORCEMENT_URL),
                    identifiers={"fda_recall_number": rec_num},
                    labels=["statutory", "openfda", "food_recall"],
                    dimensions={
                        "company": firm,
                        "city": rec.get("city"),
                        "state": rec.get("state"),
                        "status": rec.get("status"),
                        "classification": rec.get("classification"),
                        "recall_reason": rec.get("recall_reason"),
                    },
                )
            )

        notes = [
            "USDA FSIS covers federally inspected meat, poultry, and egg establishments. "
            "FDA food enforcement covers food recalls and does not list routine FDA facility "
            "inspections without a recall."
        ]
        if recall_warning:
            notes.append(recall_warning)

        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.company_name,
                "state": options.state,
                "activity": options.activity,
                "total_matches": total_matches,
                "returned_count": len(records),
                "recall_count": len(recalls),
                "note": " ".join(notes),
                "establishments": cast(JsonValue, records),
                "recalls": cast(JsonValue, recalls),
            },
            source_urls=source_urls,
            upstream_status=200,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FoodPlantInspectionsAdapter(settings, http)]
