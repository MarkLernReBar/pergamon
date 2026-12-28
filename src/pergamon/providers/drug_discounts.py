"""Hospitals and clinics in the federal 340B drug discount program.

The Health Resources and Services Administration (HRSA) posts the full list each day. The download
is a button on a page that keeps a live connection, not a file address, so a person downloads the
file and Pergamon reads it from disk. Names and phone numbers of contact persons stay out.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import tempfile
import zipfile
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import CANDIDATE_NOTE, WantedName
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ProviderNotConfigured, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.lakehouse import (
    HRSA_340B_PARQUET,
    _import_duckdb,
    _sql_path,
    note_local_copy,
)

_REPORTS = "https://340bopais.hrsa.gov/reports"
_CHUNK = 1 << 20
_MOST_PHARMACIES = 200

Json = dict[str, JsonValue]
Group = Literal["hospital", "health_center", "hiv", "family_planning", "std", "tb", "other"]
# HRSA type code: group and plain name.
TYPES: dict[str, tuple[Group, str]] = {
    "DSH": ("hospital", "disproportionate share hospital"),
    "PED": ("hospital", "children's hospital"),
    "CAN": ("hospital", "free-standing cancer hospital"),
    "CAH": ("hospital", "critical access hospital"),
    "RRC": ("hospital", "rural referral center"),
    "SCH": ("hospital", "sole community hospital"),
    "CH": ("health_center", "health center with a federal grant"),
    "FQHCLA": ("health_center", "health center look-alike"),
    "FQHC638": ("health_center", "tribal health center"),
    "UI": ("health_center", "urban Indian organization"),
    "HV": ("hiv", "Ryan White early intervention clinic"),
    "RWI": ("hiv", "Ryan White Part A"),
    "RWII": ("hiv", "Ryan White Part B"),
    "RWIIR": ("hiv", "Ryan White Part B rebate option"),
    "RWIID": ("hiv", "Ryan White Part B direct purchase"),
    "RW4": ("hiv", "Ryan White Part D"),
    "SPNS": ("hiv", "Ryan White special projects"),
    "FP": ("family_planning", "family planning clinic"),
    "STD": ("std", "sexually transmitted disease clinic"),
    "TB": ("tb", "tuberculosis clinic"),
    "HM": ("other", "hemophilia treatment center"),
    "NH": ("other", "Native Hawaiian health center"),
    "BL": ("other", "black lung clinic"),
}
_NEEDED = {
    "id340B",
    "entityType",
    "name",
    "participating",
    "participatingStartDate",
    "streetAddress",
    "npiNumbers",
    "contractPharmacies",
    "editDate",
}
_COLUMNS = {
    "id_340b": "VARCHAR",
    "parent_id": "VARCHAR",
    "type_code": "VARCHAR",
    "name": "VARCHAR",
    "site": "VARCHAR",
    "words": "VARCHAR",
    "participating": "BOOLEAN",
    "started": "VARCHAR",
    "ended": "VARCHAR",
    "end_reason": "VARCHAR",
    "street": "VARCHAR",
    "city": "VARCHAR",
    "state": "VARCHAR",
    "zip": "VARCHAR",
    "medicare_number": "VARCHAR",
    "grant_number": "VARCHAR",
    "npis": "VARCHAR[]",
    "pharmacies": "INTEGER",
    "pharmacy_list": "VARCHAR",
    "edited": "VARCHAR",
}


# --- One-time import ----------------------------------------------------------------------------


def _records(stream: io.TextIOBase) -> Iterator[Json]:
    """Read one array of objects without holding the 280 MB file in memory."""
    text = stream.read(_CHUNK).lstrip("\ufeff")
    head = re.match(r'\s*\{\s*"coveredEntities"\s*:\s*\[', text)
    if not head:
        raise ValueError("Not the HRSA Covered Entity Daily Export (JSON) file")
    decoder = json.JSONDecoder()
    at = head.end()
    while True:
        gap = re.compile(r"[\s,]*").match(text, at)
        at = gap.end() if gap else at
        if text[at : at + 1] == "]":
            return
        try:
            if at >= len(text):
                raise ValueError("more to read")
            row, end = decoder.raw_decode(text, at)
        except ValueError:
            more = stream.read(_CHUNK)
            if not more:
                raise ValueError("The HRSA file is cut off. Download it again") from None
            text, at = text[at:] + more, 0
            continue
        if not isinstance(row, dict):
            raise ValueError("The HRSA file changed: a row is not an object")
        yield row
        at = end


def _clean(value: object) -> str | None:
    return " ".join(str(value).split()) or None if value is not None else None


def _day(value: object) -> str | None:
    text = _clean(value)
    return text[:10] if text else None


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", re.sub(r"['\u2019.]", "", text).upper()))


def _row(raw: dict[str, Any], today: str) -> Json:
    if missing := _NEEDED - raw.keys():
        raise ValueError(f"The HRSA file changed. A row lacks {sorted(missing)}")
    if raw["participating"] not in ("TRUE", "FALSE"):
        raise ValueError("The HRSA file changed. participating is not TRUE or FALSE")
    place = raw["streetAddress"] or {}
    active = [
        {
            "name": _clean(p.get("name")),
            "city": _clean((p.get("address") or {}).get("city")),
            "state": (p.get("address") or {}).get("state"),
            "since": _day(p.get("beginDate")),
        }
        for p in raw["contractPharmacies"] or []
        if (_day(p.get("beginDate")) or "") <= today
        and (_day(p.get("terminationDate")) or "9999") > today
    ]
    name, site = _clean(raw["name"]) or "", _clean(raw.get("subName"))
    lines = [_clean(place.get(f"addressLine{n}")) for n in (1, 2, 3)]
    return {
        "id_340b": _clean(raw["id340B"]),
        "parent_id": _clean(raw.get("parentId340B")),
        "type_code": _clean(raw["entityType"]),
        "name": name,
        "site": site,
        "words": f" {_plain(name)} {_plain(site or '')} ",
        "participating": raw["participating"] == "TRUE",
        "started": _day(raw["participatingStartDate"]),
        "ended": _day(raw.get("terminationDate")),
        "end_reason": _clean(raw.get("terminationReason")),
        "street": ", ".join(line for line in lines if line) or None,
        "city": _clean(place.get("city")),
        "state": place.get("state"),
        "zip": place.get("zip"),
        "medicare_number": _clean(raw.get("cmsCertificationNumber")),
        "grant_number": _clean(raw.get("grantNumber")),
        "npis": sorted(
            {str(n["npiNumber"]) for n in raw["npiNumbers"] or [] if n.get("npiNumber")}
        ),
        "pharmacies": len(active),
        "pharmacy_list": json.dumps(active) if active else None,
        "edited": _day(raw["editDate"]),
    }


def import_hrsa_340b(source_file: Path, store_dir: Path) -> dict[str, JsonValue]:
    """Keep each covered entity of the daily export, without its contact persons."""
    duckdb = _import_duckdb()
    store_dir.mkdir(parents=True, exist_ok=True)
    target = store_dir / HRSA_340B_PARQUET
    partial = target.with_suffix(".partial")
    today = datetime.now(UTC).date().isoformat()
    count = 0
    with tempfile.TemporaryDirectory(dir=store_dir) as scratch:
        lines = Path(scratch) / "rows.ndjson"
        with lines.open("w", encoding="utf-8") as out:
            if zipfile.is_zipfile(source_file):
                with zipfile.ZipFile(source_file) as archive:
                    member = next(
                        (m for m in archive.namelist() if m.upper().endswith(".JSON")), None
                    )
                    if member is None:
                        raise ValueError("The zip holds no JSON file. Pick the JSON export")
                    with archive.open(member) as packed:
                        for raw in _records(io.TextIOWrapper(packed, encoding="utf-8")):
                            out.write(json.dumps(_row(raw, today)) + "\n")
                            count += 1
            else:
                with source_file.open(encoding="utf-8") as plain:
                    for raw in _records(plain):
                        out.write(json.dumps(_row(raw, today)) + "\n")
                        count += 1
        if not count:
            raise ValueError("The HRSA file holds no covered entities")
        shape = "{" + ", ".join(f"{k}: '{v}'" for k, v in _COLUMNS.items()) + "}"
        con = duckdb.connect()
        try:
            con.execute(
                f"COPY (SELECT * FROM read_json('{_sql_path(lines)}', "
                f"format='newline_delimited', columns={shape})) "
                f"TO '{_sql_path(partial)}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
        finally:
            con.close()
    partial.replace(target)
    return {
        "dataset": "hrsa-340b",
        "output_path": str(target),
        "row_count": count,
        "imported_at": datetime.now(UTC).isoformat(),
    }


# --- Search -------------------------------------------------------------------------------------


class EntitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words that start words of the organization or site name, in any order. Punctuation, "
            "Inc and short forms such as Assn or Ctr do not matter."
        ),
    )
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$", description="Two letters.")
    city: str | None = Field(default=None, min_length=2, max_length=60)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    npi: str | None = Field(default=None, pattern=r"^\d{10}$", description="National Provider ID.")
    medicare_number: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6}$",
        description="CMS Certification Number (CCN) of a hospital. Also finds its other sites.",
    )
    grant_number: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{6,16}$")
    group: Group | None = Field(default=None, description="Kind of hospital or clinic.")
    status: Literal["in_program", "ended", "starts_later", "any"] = "in_program"
    main_sites_only: bool = Field(
        default=False,
        description="Leave out the other sites of a hospital. Clinics carry no such mark.",
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)

    @model_validator(mode="after")
    def check(self) -> EntitySearch:
        if not any(
            (
                self.name,
                self.state,
                self.city,
                self.zip_code,
                self.npi,
                self.medicare_number,
                self.grant_number,
            )
        ):
            raise ValueError("Give a name, place, npi, medicare_number or grant_number")
        if self.name and not _plain(self.name):
            raise ValueError("name needs a letter or a digit")
        return self


class EntityGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    id_340b: str = Field(pattern=r"^[A-Za-z0-9-]{3,20}$", description="340B ID, such as DSH010005.")


_STATUS = (
    "CASE WHEN participating THEN 'in_program' WHEN ended IS NULL AND started > ? "
    "THEN 'starts_later' ELSE 'ended' END"
)


def _where(options: EntitySearch) -> tuple[str, list[Any]]:
    parts: list[str] = []
    bound: list[Any] = []

    def add(sql: str, value: object) -> None:
        parts.append(sql)
        bound.append(value)

    for forms in WantedName(options.name).starts() if options.name else []:
        parts.append(f"({' OR '.join('words LIKE ?' for _ in forms)})")
        bound.extend(f"% {form}%" for form in forms)
    if options.state:
        add("state = ?", options.state.upper())
    if options.city:
        add("upper(city) = ?", " ".join(options.city.upper().split()))
    if options.zip_code:
        add("zip = ?", options.zip_code)
    if options.npi:
        add("list_contains(npis, ?)", options.npi)
    if options.medicare_number:
        add("medicare_number = ?", options.medicare_number.upper())
    if options.grant_number:
        add("grant_number = ?", options.grant_number.upper())
    if options.group:
        codes = [code for code, (group, _) in TYPES.items() if group == options.group]
        parts.append(f"type_code IN ({', '.join('?' * len(codes))})")
        bound.extend(codes)
    if options.main_sites_only:
        parts.append("parent_id IS NULL")
    if options.status != "any":
        add("status = ?", options.status)
    return " AND ".join(parts) or "true", bound


def _query(
    path: Path, where: str, bound: list[Any], limit: int, offset: int, starts: str = ""
) -> tuple[list[dict[str, Any]], int, str]:
    con = _import_duckdb().connect()
    today = datetime.now(UTC).date().isoformat()
    source = f"(SELECT *, {_STATUS} AS status FROM read_parquet(?))"
    head = [today, str(path)]
    try:
        cursor = con.execute(
            f"SELECT * FROM {source} WHERE {where} "
            "ORDER BY NOT starts_with(words, ?), parent_id IS NOT NULL, name, id_340b "
            "LIMIT ? OFFSET ?",
            [*head, *bound, starts, limit, offset],
        )
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
        total = con.execute(f"SELECT count(*) FROM {source} WHERE {where}", [*head, *bound])
        count = total.fetchone()
        for row in rows:
            sites = con.execute(
                "SELECT count(*) FROM read_parquet(?) WHERE parent_id = ? AND participating",
                [str(path), row["id_340b"]],
            ).fetchone()
            row["other_sites"] = int(sites[0]) if sites else 0
        newest = con.execute("SELECT max(edited) FROM read_parquet(?)", [str(path)]).fetchone()
        return rows, int(count[0]) if count else 0, str(newest[0]) if newest else ""
    finally:
        con.close()


def _entity(row: dict[str, Any]) -> Json:
    group, kind = TYPES.get(row["type_code"], (None, None))
    return {
        "id_340b": row["id_340b"],
        "name": row["name"],
        "site": row["site"],
        "status": row["status"],
        "group": group,
        "kind": kind,
        "type_code": row["type_code"],
        "started": row["started"],
        "ended": row["ended"],
        "end_reason": row["end_reason"],
        "street": row["street"],
        "city": row["city"],
        "state": row["state"],
        "zip": row["zip"],
        "medicare_number": row["medicare_number"],
        "grant_number": row["grant_number"],
        "npis": row["npis"] or [],
        "parent_id": row["parent_id"],
        "other_sites_in_program": row["other_sites"],
        "contract_pharmacies": row["pharmacies"],
        "last_edited": row["edited"],
    }


class DrugDiscountAdapter(SourceAdapter):
    provider_id = "hrsa-340b"

    def __init__(self, settings: Settings) -> None:
        self._store = settings.lakehouse_dir
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"entities.search", "entities.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="340B drug discount program",
            description=(
                "Hospitals, health centers and clinics that buy medicines at 340B prices, with "
                "start and end dates and their contract pharmacies. Needs a one-time import of a "
                "free HRSA file."
            ),
            homepage=_REPORTS,
            license="US government work",
            attribution="Health Resources and Services Administration (HRSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="entities.search",
                    summary=(
                        "Is this hospital or clinic in the 340B drug discount program, since when, "
                        "and which others in the state are?"
                    ),
                    input_model=EntitySearch,
                ),
                CapabilityDescriptor(
                    id="entities.get",
                    summary=(
                        "Read one 340B hospital or clinic with the contract pharmacies that "
                        "dispense its medicines."
                    ),
                    input_model=EntityGet,
                ),
            ),
        )

    def check_configuration(self) -> None:
        self._local()

    def _local(self) -> Path:
        local = self._store / HRSA_340B_PARQUET if self._store else None
        if not local or not local.is_file():
            raise ProviderNotConfigured(
                "Import the 340B list once. Open "
                f"{_REPORTS} in a browser, download Covered Entity Daily Export (JSON), set "
                "PERGAMON_LAKEHOUSE_DIR, then run: "
                'uvx --from "pergamon[lakehouse] @ git+https://github.com/MarkLernReBar/pergamon" '
                "pergamon lakehouse import hrsa-340b --file FILE.zip"
            )
        return local

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        local = self._local()
        if isinstance(options, EntitySearch):
            where, bound = _where(options)
            limit, offset = options.limit, options.offset
        elif isinstance(options, EntityGet):
            where, bound = "id_340b = ?", [options.id_340b.upper()]
            limit, offset = 2, 0
        else:
            raise UpstreamError(f"Unsupported request: {capability_id}")
        name = options.name if isinstance(options, EntitySearch) else None
        starts = f" {' '.join(WantedName(name).core)}" if name else ""
        rows, total, newest = await asyncio.to_thread(
            _query, local, where, bound, limit, offset, starts
        )
        found = [_entity(row) for row in rows]
        items: list[Primitive] = [
            Organization(
                id=f"{self.provider_id}:{row['id_340b']}",
                provider=self.provider_id,
                title=str(row["site"] or row["name"]),
                name=str(row["name"]),
                summary=f"340B status: {str(row['status']).replace('_', ' ')}",
                url=_REPORTS,
                location=", ".join(str(row[k]) for k in ("city", "state") if row[k]) or None,
                identifiers={"id_340b": str(row["id_340b"])},
                attributes=row,
            )
            for row in found
        ]
        common: Json = {
            "list_date": newest or None,
            "days_old": _age(newest),
            "local_copy_imported": note_local_copy(local),
        }
        if isinstance(options, EntityGet):
            if not rows:
                raise ResourceNotFound(f"The 340B list has no ID {options.id_340b}")
            pharmacies = json.loads(rows[0]["pharmacy_list"] or "[]")
            data: Json = {
                "entity": found[0],
                "pharmacies": pharmacies[:_MOST_PHARMACIES],
                **common,
                "note": f"Up to {_MOST_PHARMACIES} contract pharmacies that were active on the day "
                "of the import. contract_pharmacies has the full count.",
            }
            return AdapterResult(data=data, primitives=items, source_urls=[_REPORTS])
        end = offset + len(rows)
        note = ""
        if name:
            wanted = WantedName(name)
            for row in found:
                row["name_match"] = wanted.label(str(row["name"]), str(row["site"] or ""))
            note = f" {CANDIDATE_NOTE}"
        return AdapterResult(
            data={
                "entities": cast(JsonValue, found),
                "count": len(found),
                "total": total,
                **common,
                "note": "list_date is the newest edit in the imported file. HRSA changes the list "
                "each day, so import a new file when days_old is high. One organization often has "
                "many sites, and a clinic with two grants is listed twice. A site can end while "
                "the organization stays in the program. Names of contact persons are left out."
                + note,
            },
            primitives=items,
            source_urls=[_REPORTS],
            page=Page(total=total, next_cursor=str(end) if end < total else None),
        )


def _age(day: str) -> int | None:
    try:
        return (datetime.now(UTC).date() - date.fromisoformat(day)).days
    except ValueError:
        return None


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [DrugDiscountAdapter(settings)]
