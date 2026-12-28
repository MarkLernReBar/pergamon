"""Meat, poultry and egg plants that USDA inspects, with FDA food recalls as candidates.

The Food Safety and Inspection Service (FSIS) publishes the directory of its plants as one CSV
file. It says where USDA inspects and never how an inspection went. ``fda-inspections`` has the
visits of the FDA and their results.

A recall comes from the reader of ``openfda:recalls.search``. The FDA names the recalling firm and
no plant, so a recall is only a candidate for a plant with a similar name.

E-mail addresses are never returned.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import CANDIDATE_NOTE, MATCHES, WantedName, name_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitives import Observation, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.government import OpenFDAAdapter, OpenFDARecallsOptions

FSIS_HOST = "www.fsis.usda.gov"
OPENFDA_HOST = "api.fda.gov"

FSIS_MPI_CSV_URL = (
    "https://www.fsis.usda.gov/sites/default/files/media_file/documents/"
    "MPI_Directory_by_Establishment_Name.csv"
)
_MOST_RECALLS = 100
_CANDIDATES_SHOWN = 3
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
            "With company_name, also look up FDA food recalls of firms with this name, in every "
            "state. USDA runs the recalls of meat, poultry and egg products, and those are not "
            "read here."
        ),
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum matching establishments to return (1 to 50).",
    )
    offset: int = Field(default=0, ge=0, le=20_000, description="Plants to skip, for paging.")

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
        if self.company_name and not name_words(self.company_name):
            raise ValueError("company_name needs a letter or a digit")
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


def _recall(row: dict[str, Any], source_url: str) -> dict[str, JsonValue]:
    return {
        "recall_number": _clean(row.get("recall_number")),
        "company": _clean(row.get("recalling_firm")),
        "city": _clean(row.get("city")),
        "state": (_clean(row.get("state")) or "").upper()[:2] or None,
        "classification": _clean(row.get("classification")),
        "status": _clean(row.get("status")),
        "report_date": _iso_date(_clean(row.get("report_date"))),
        "recall_reason": _clean(row.get("reason_for_recall")),
        "product_description": _clean(row.get("product_description")),
        "source_url": source_url,
    }


def _candidates(
    plant: _FsisPlant, recalls: list[dict[str, JsonValue]]
) -> list[dict[str, JsonValue]]:
    """Recalls of firms whose name is the plant's or starts with it, the newest first.

    A firm that only shares a word with the plant is another company more often than not.
    """
    wanted = [WantedName(name) for name in (plant.company, *plant.dbas) if name_words(name)]
    found: list[dict[str, JsonValue]] = []
    for recall in recalls:
        firm = str(recall["company"])
        ranks = [rank for one in wanted if (rank := one.rank(firm)) is not None and rank < 3]
        if not ranks:
            continue
        same_state = recall["state"] == plant.state
        same_city = same_state and str(recall["city"]).casefold() == str(plant.city).casefold()
        found.append(
            {
                "recall_number": recall["recall_number"],
                "company": firm,
                "name_match": WantedName(plant.company).match(firm) or "trade_name",
                "firm_place": "same city"
                if same_city
                else "same state"
                if same_state
                else "another state",
                "report_date": recall["report_date"],
                "recall_reason": recall["recall_reason"],
            }
        )
    return found


def _own_reason(candidates: list[dict[str, JsonValue]] | None) -> JsonValue:
    """The reason of the newest recall whose firm has the plant's name and stands in its city."""
    return next(
        (
            one["recall_reason"]
            for one in candidates or []
            if one["name_match"] in MATCHES[:2] and one["firm_place"] == "same city"
        ),
        None,
    )


class FoodPlantInspectionsAdapter(SourceAdapter):
    """Search the plants that USDA FSIS inspects."""

    provider_id = "food-plant-inspections"
    discovery_hosts = (FSIS_HOST, OPENFDA_HOST)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        self._fda = OpenFDAAdapter(settings, http)
        self._memory = Memory(ttl_seconds=_CACHE_TTL_SECONDS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USDA inspected meat, poultry and egg plants",
            description=(
                "The USDA FSIS directory of US meat, poultry and egg plants under federal "
                "inspection, with address, phone, activities and size. It lists the plants and "
                "gives no inspection results. fda-inspections has FDA inspections of other food, "
                "drug and device sites and their results."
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
                        "Which meat, poultry and egg plants does USDA inspect? Search the FSIS "
                        "directory by company, state or activity. Adds FDA food recalls of firms "
                        "with a similar name as candidates."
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
                allowed_hosts=(FSIS_HOST,),
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            ensure_success(result, provider=self.provider_id)
            return await asyncio.to_thread(_parse_fsis_csv, result.content)

        return await self._memory.remember("fsis-mpi-directory", _build)

    async def _fetch_fda_recalls(
        self, company_name: str
    ) -> tuple[list[dict[str, JsonValue]], int | None, list[str]]:
        """The newest FDA food recalls of firms with these words, and how many there are.

        The state of a plant is no filter, because the FDA often gives the head office.
        """
        options = OpenFDARecallsOptions(category="food", company=company_name, limit=_MOST_RECALLS)
        result = await self._fda.execute("recalls.search", options, request_id="recalls")
        rows = cast(list[dict[str, Any]], cast(dict[str, Any], result.data)["results"])
        recalls = [_recall(row, result.source_urls[0]) for row in rows]
        if any(not recall["company"] for recall in recalls):
            raise UpstreamError("openFDA sent a recall without its firm")
        total = result.page.total if result.page else None
        return recalls, total, result.source_urls

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "establishments.search" or not isinstance(
            options, FoodPlantSearchInput
        ):
            raise UpstreamError("Expected establishments.search with FoodPlantSearchInput.")

        plants = await self._load_plants()
        source_urls = [FSIS_MPI_CSV_URL]
        # None means that nobody looked, which is not the same as none found.
        recalls: list[dict[str, JsonValue]] | None = None
        recall_total: int | None = None
        notes = [
            "The directory lists meat, poultry and egg plants under federal inspection. A plant "
            "under state inspection, or one that makes other food, is not in it. It gives no "
            "inspection results."
        ]
        if options.company_name and options.include_recalls:
            try:
                recalls, recall_total, urls = await self._fetch_fda_recalls(options.company_name)
                source_urls += urls
                notes.append(
                    "recalls are the FDA food recalls of every firm with these words in its name, "
                    "in any state. recall_candidates ties them to a plant by name only, so check "
                    "the firm and place before you say that a plant had a recall. recall_reason is "
                    "filled only for a firm of the plant's name in its city. USDA runs the "
                    "recalls of meat, poultry and egg products, and those are not here."
                )
                if recall_total is not None and recall_total > len(recalls):
                    notes.append(
                        f"The newest {len(recalls)} of {recall_total:,} recall rows are compared. "
                        "Use openfda recalls.search for the rest."
                    )
            except UpstreamError as exc:
                note_unread()
                notes.append(
                    f"The FDA recalls could not be read, so they are unknown. {exc.message}"
                )
        else:
            notes.append("Recalls were not looked up. They need company_name.")

        wanted = WantedName(options.company_name) if options.company_name else None
        needle = options.company_name.casefold() if options.company_name else None
        act_needle = options.activity.casefold() if options.activity else None

        matched: list[_FsisPlant] = []
        for plant in plants:
            if options.state and plant.state != options.state:
                continue
            if (
                wanted
                and needle
                and needle not in plant.search_blob
                and not wanted.match(plant.company, *plant.dbas)
            ):
                continue
            if act_needle and not any(act_needle in a.casefold() for a in plant.activities):
                continue
            matched.append(plant)
        if wanted:
            notes.append(CANDIDATE_NOTE)

        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for plant in matched[options.offset : options.offset + options.limit]:
            candidates = None if recalls is None else _candidates(plant, recalls)
            reason = _own_reason(candidates)
            hq = ", ".join(part for part in (plant.city, plant.state, plant.zip_code) if part)
            records.append(
                {
                    "establishment_number": plant.establishment_number,
                    "company": plant.company,
                    **({"name_match": wanted.label(plant.company, *plant.dbas)} if wanted else {}),
                    "dbas": list(plant.dbas),
                    "street": plant.street,
                    "city": plant.city,
                    "state": plant.state,
                    "zip": plant.zip_code,
                    "county": plant.county,
                    "phone": plant.phone,
                    "activities": list(plant.activities),
                    "grant_date": plant.grant_date,
                    "size": plant.size,
                    "recall_reason": reason,
                    "recall_candidate_count": None if candidates is None else len(candidates),
                    "recall_candidates": cast(
                        JsonValue, None if candidates is None else candidates[:_CANDIDATES_SHOWN]
                    ),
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

        shown = (recalls or [])[: options.limit]
        primitives += [self._observation(recall) for recall in shown]
        end = options.offset + len(records)
        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.company_name,
                "state": options.state,
                "activity": options.activity,
                "total_matches": len(matched),
                "returned_count": len(records),
                "recall_count": None if recalls is None else recall_total,
                "note": " ".join(notes),
                "establishments": cast(JsonValue, records),
                "recalls_checked": recalls is not None,
                "recalls": cast(JsonValue, None if recalls is None else shown),
            },
            source_urls=source_urls,
            page=Page(
                total=len(matched),
                next_cursor=str(end) if records and end < len(matched) else None,
            ),
            upstream_status=200,
        )

    def _observation(self, recall: dict[str, JsonValue]) -> Observation:
        day = str(recall["report_date"] or "")
        try:
            observed = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            observed = None
        number, firm = str(recall["recall_number"]), str(recall["company"])
        return Observation(
            provider=self.provider_id,
            id=f"{self.provider_id}:fda-recall:{number}",
            title=f"{firm} — FDA food recall {number}",
            metric="fda_food_enforcement",
            value=recall["classification"] or recall["status"] or "Recall",
            observed_at=observed,
            url=str(recall["source_url"]),
            identifiers={"fda_recall_number": number},
            labels=["statutory", "openfda", "food_recall"],
            dimensions={
                key: recall[key]
                for key in ("company", "city", "state", "status", "classification", "recall_reason")
            },
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FoodPlantInspectionsAdapter(settings, http)]
