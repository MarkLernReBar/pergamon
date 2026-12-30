"""France market slice: active businesses by primary NAF code with a local establishment.

Recherche d'entreprises filters two different things. `activite_principale` and
`etat_administratif` apply to the legal unit (SIREN). `departement` applies to
establishments (SIRET), and the response lists those establishments under
`matching_etablissements`. The head office (`siege`) can sit in another department,
and the matched establishments include closed ones. A business is therefore reported
only when this module can prove from the response that
  1. the unit is active and its primary NAF equals the requested code,
  2. sole traders are included unless ``include_sole_traders=False``, and
  3. at least one returned establishment is open and its INSEE commune code lies in
     the requested department.
Every other upstream row is returned under `excluded` with its reason, never dropped.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, Page
from pergamon.errors import UpstreamError
from pergamon.primitive_utils import primitive_id, string_value
from pergamon.primitives import Organization, Primitive
from pergamon.providers.utils import as_object, optional_int

PROVIDER_ID = "fr-recherche-entreprises"
RECORD_URL = "https://annuaire-entreprises.data.gouv.fr/entreprise/{siren}"
ESTABLISHMENT_URL = "https://annuaire-entreprises.data.gouv.fr/etablissement/{siret}"
# Upstream rejects page * per_page > 10 000 and caps total_results at 10 000.
RESULT_WINDOW = 10_000
MATCHING_LIMIT = 100
MAX_LOCAL_SIRETS = 10

DEPARTMENT_PATTERN = (
    r"^(0[1-9]|1[0-9]|2[1-9]|[3-8][0-9]|9[0-5]|2[AB]"
    r"|97[1-8]|98[46-9])$"
)
ACTIVITY_PATTERN = r"^[0-9]{2}\.[0-9]{2}[A-Z]$"

ExclusionReason = Literal[
    "missing_siren",
    "legal_unit_not_active",
    "naf_mismatch",
    "natural_person",
    "no_matched_establishment_returned",
    "no_open_establishment_in_department",
]


class FranceMarketOptions(BaseModel, extra="forbid"):
    activity: str = Field(
        pattern=ACTIVITY_PATTERN,
        description="Primary NAF rev. 2 code of the legal unit, for example 62.01Z.",
    )
    department: str = Field(
        pattern=DEPARTMENT_PATTERN,
        description=(
            "INSEE department code of a local establishment: "
            "01-95 (not 20), 2A, 2B, 971-978, 984, 986-989."
        ),
    )
    limit: int = Field(default=10, ge=1, le=25, description="Upstream maximum is 25 per page.")
    page: int = Field(default=1, ge=1, le=10_000)
    include_sole_traders: bool = Field(
        default=True,
        description=(
            "Include sole traders (entrepreneurs individuels). Set false for corporate "
            "legal entities only."
        ),
    )

    @model_validator(mode="after")
    def _inside_result_window(self) -> Self:
        if self.page * self.limit > RESULT_WINDOW:
            raise ValueError(
                f"page * limit must not exceed {RESULT_WINDOW}: the upstream service refuses "
                "to page deeper than its 10 000 result window"
            )
        return self


class LocalEstablishment(BaseModel):
    siret: str
    address: str | None
    postal_code: str | None
    commune_code: str
    commune: str | None
    department: str
    is_head_office: bool
    created: str | None
    naf: str | None


class FranceMarketRecord(BaseModel):
    siren: str
    name: str
    legal_name: str | None
    jurisdiction: Literal["FR"] = "FR"
    status: Literal["active"] = "active"
    naf: str
    naf25: str | None
    legal_form: str | None
    size_category: str | None
    created: str | None
    register_updated: str | None
    head_office_siret: str | None
    head_office_address: str | None
    head_office_department: str | None
    head_office_in_department: bool
    open_establishments_nationwide: int | None
    local: LocalEstablishment
    local_open_establishments: int
    local_closed_establishments: int
    local_establishments_truncated: bool
    local_sirets: list[str]
    record_url: str


class FranceMarketExclusion(BaseModel):
    siren: str | None
    reason: ExclusionReason
    detail: str


def department_of_commune(code: str | None) -> str | None:
    """INSEE department of a 5-character commune code (2A/2B and 97x/98x use their own form)."""
    if code is None or len(code) != 5:
        return None
    prefix = code[:3] if code[:2] in ("97", "98") else code[:2]
    return prefix.upper()


def market_params(options: FranceMarketOptions) -> dict[str, str | int]:
    params: dict[str, str | int] = {
        "activite_principale": options.activity,
        "departement": options.department,
        "etat_administratif": "A",
        "minimal": "true",
        "include": "siege,matching_etablissements",
        "limite_matching_etablissements": MATCHING_LIMIT,
        "page": options.page,
        "per_page": options.limit,
    }
    if not options.include_sole_traders:
        params["est_entrepreneur_individuel"] = "false"
    return params


def _obj(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _text(item: Mapping[str, JsonValue], key: str) -> str | None:
    return string_value(item.get(key))


def _row_objects(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    if not isinstance(value, list):
        raise UpstreamError("recherche-entreprises response has no results array")
    rows: list[dict[str, JsonValue]] = []
    for item in value:
        if not isinstance(item, dict):
            raise UpstreamError("recherche-entreprises returned a result that is not an object")
        rows.append(item)
    return rows


def _local_establishment(
    establishment: dict[str, JsonValue], department: str
) -> LocalEstablishment | None:
    siret = _text(establishment, "siret")
    commune_code = _text(establishment, "commune")
    if not siret or commune_code is None:
        return None
    if _text(establishment, "etat_administratif") != "A":
        return None
    if department_of_commune(commune_code) != department:
        return None
    return LocalEstablishment(
        siret=siret,
        address=_text(establishment, "adresse"),
        postal_code=_text(establishment, "code_postal"),
        commune_code=commune_code,
        commune=_text(establishment, "libelle_commune"),
        department=department,
        is_head_office=establishment.get("est_siege") is True,
        created=_text(establishment, "date_creation"),
        naf=_text(establishment, "activite_principale"),
    )


def _classify(
    row: dict[str, JsonValue], options: FranceMarketOptions
) -> FranceMarketRecord | FranceMarketExclusion:
    siren = _text(row, "siren")
    if siren is None or len(siren) != 9 or not siren.isdigit():
        return FranceMarketExclusion(
            siren=siren, reason="missing_siren", detail="No 9-digit SIREN in the row."
        )
    legal_form = _text(row, "nature_juridique")
    if not options.include_sole_traders and legal_form is not None and legal_form.startswith("1"):
        return FranceMarketExclusion(
            siren=siren,
            reason="natural_person",
            detail=(
                f"Legal form {legal_form} is a sole trader excluded by include_sole_traders=False."
            ),
        )
    if _text(row, "etat_administratif") != "A":
        return FranceMarketExclusion(
            siren=siren,
            reason="legal_unit_not_active",
            detail=f"Legal unit state is {_text(row, 'etat_administratif')!r}, not 'A'.",
        )
    naf = _text(row, "activite_principale")
    if naf != options.activity:
        return FranceMarketExclusion(
            siren=siren,
            reason="naf_mismatch",
            detail=f"Legal unit primary NAF is {naf!r}, not {options.activity!r}.",
        )
    matched = row.get("matching_etablissements")
    raw = [item for item in matched if isinstance(item, dict)] if isinstance(matched, list) else []
    if not raw:
        return FranceMarketExclusion(
            siren=siren,
            reason="no_matched_establishment_returned",
            detail="The upstream row carried no matching establishment to prove a local presence.",
        )
    local = [
        place
        for place in (_local_establishment(item, options.department) for item in raw)
        if place is not None
    ]
    if not local:
        return FranceMarketExclusion(
            siren=siren,
            reason="no_open_establishment_in_department",
            detail=(
                f"{len(raw)} matched establishment(s) returned, none open with a commune code in "
                f"department {options.department}."
            ),
        )
    primary = next((place for place in local if place.is_head_office), local[0])
    siege = _obj(row.get("siege"))
    siege_commune = _text(siege, "commune")
    siege_department = _text(siege, "departement") or department_of_commune(siege_commune)
    name = _text(row, "nom_complet") or _text(row, "nom_raison_sociale") or siren
    return FranceMarketRecord(
        siren=siren,
        name=name,
        legal_name=_text(row, "nom_raison_sociale"),
        naf=naf,
        naf25=_text(row, "activite_principale_naf25"),
        legal_form=legal_form,
        size_category=_text(row, "categorie_entreprise"),
        created=_text(row, "date_creation"),
        register_updated=_text(row, "date_mise_a_jour_insee"),
        head_office_siret=_text(siege, "siret"),
        head_office_address=_text(siege, "adresse"),
        head_office_department=siege_department,
        head_office_in_department=siege_department == options.department,
        open_establishments_nationwide=optional_int(row.get("nombre_etablissements_ouverts")),
        local=primary,
        local_open_establishments=len(local),
        local_closed_establishments=len(raw) - len(local),
        local_establishments_truncated=len(raw) >= MATCHING_LIMIT,
        local_sirets=[place.siret for place in local[:MAX_LOCAL_SIRETS]],
        record_url=RECORD_URL.format(siren=siren),
    )


def _attributes(record: FranceMarketRecord) -> dict[str, JsonValue]:
    values: dict[str, JsonValue] = {
        "status": record.status,
        "naf": record.naf,
        "naf25": record.naf25,
        "legal_form": record.legal_form,
        "size_category": record.size_category,
        "registration_date": record.created,
        "register_updated": record.register_updated,
        "department": record.local.department,
        "local_siret": record.local.siret,
        "local_commune": record.local.commune,
        "local_postal_code": record.local.postal_code,
        "local_is_head_office": record.local.is_head_office,
        "local_open_establishments": record.local_open_establishments,
        "local_closed_establishments": record.local_closed_establishments,
        "local_establishments_truncated": record.local_establishments_truncated,
        "head_office_department": record.head_office_department,
        "head_office_in_department": record.head_office_in_department,
        "open_establishments_nationwide": record.open_establishments_nationwide,
        "local_sirets": list(record.local_sirets),
    }
    return {key: value for key, value in values.items() if value is not None}


def _primitive(record: FranceMarketRecord) -> Primitive:
    identifiers = {
        "siren": record.siren,
        "naf": record.naf,
        "siret_local": record.local.siret,
    }
    if record.head_office_siret:
        identifiers["siret_head_office"] = record.head_office_siret
    place = " ".join(part for part in (record.local.postal_code, record.local.commune) if part)
    return Organization(
        id=primitive_id(PROVIDER_ID, "market", record.siren, record.local.department),
        provider=PROVIDER_ID,
        title=record.name,
        name=record.name,
        legal_name=record.legal_name,
        url=record.record_url,
        identifiers=identifiers,
        jurisdiction="FR",
        headquarters=record.head_office_address,
        location=record.local.address or place or None,
        industry=record.naf,
        attributes=_attributes(record),
    )


def build_market_result(
    payload: JsonValue, url: str, options: FranceMarketOptions
) -> AdapterResult:
    body = as_object(payload, context="recherche-entreprises response")
    rows = _row_objects(body.get("results"))
    records: list[FranceMarketRecord] = []
    excluded: list[FranceMarketExclusion] = []
    for row in rows:
        verdict = _classify(row, options)
        if isinstance(verdict, FranceMarketRecord):
            records.append(verdict)
        else:
            excluded.append(verdict)
    if len(records) + len(excluded) != len(rows):
        raise UpstreamError("recherche-entreprises rows were not all accounted for")
    if rows and not records:
        for key in ("etat_administratif", "activite_principale", "matching_etablissements"):
            if not any(key in row for row in rows):
                raise UpstreamError(
                    f"recherche-entreprises sent no {key} on any row, so this is not evidence "
                    "that no company matches"
                )

    total = optional_int(body.get("total_results"))
    if total is None:
        raise UpstreamError("recherche-entreprises response has no total_results")
    capped = total >= RESULT_WINDOW
    reachable = min(total, RESULT_WINDOW)
    has_next = options.page * options.limit < reachable
    return AdapterResult(
        data={
            "query": {
                "activity": options.activity,
                "department": options.department,
                "limit": options.limit,
                "page": options.page,
                "include_sole_traders": options.include_sole_traders,
            },
            "basis": {
                "jurisdiction": "FR",
                "register": "SIRENE (INSEE) and RNE (INPI) via Recherche d'entreprises",
                "unit": "legal unit (SIREN) with a local establishment (SIRET)",
                "filters": {
                    "legal_unit_active": True,
                    "legal_unit_primary_naf": options.activity,
                    "natural_persons_excluded": not options.include_sole_traders,
                    "open_establishment_in_department": options.department,
                },
                "department_proof": "INSEE commune code of an open matched establishment",
                "notes": [
                    "The head office may be in another department; head_office_in_department "
                    "says which.",
                    "The register can lag reality and can be incomplete; register_updated is the "
                    "INSEE update time of the legal unit.",
                    "Upstream order is stable but not documented as a ranking.",
                ],
            },
            "records": [record.model_dump(mode="json") for record in records],
            "count": len(records),
            "excluded": [item.model_dump(mode="json") for item in excluded],
            "excluded_count": len(excluded),
            "upstream_rows": len(rows),
            "upstream_total": total,
            "upstream_total_is_lower_bound": capped,
            "result_window": RESULT_WINDOW,
            "page": options.page,
            "has_next": has_next,
        },
        source_urls=[url],
        page=Page(
            next_cursor=str(options.page + 1) if has_next else None,
            total=None if capped else total,
        ),
        primitives=[_primitive(record) for record in records],
    )
