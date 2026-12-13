"""US filing research from an independent public snapshot of SEC EDGAR bulk data.

This provider never contacts SEC.gov. Its source is the public Hugging Face dataset
`syncster-data/economic-data` (folder `sec/`), which re-hosts the SEC's bulk
`submissions` and `companyfacts` files as zstd Parquet and says so in its README:
public-domain U.S. government data, unchanged apart from format, not endorsed by the SEC.

Two halves share one local SQLite store:

- `FilingsImporter` (needs the optional `pyarrow` extra) copies the rows for chosen CIKs
  out of the remote Parquet parts using HTTP range reads, pinned to one dataset revision.
  It reads Parquet footers and column chunks, never whole tables.
- `PublicFilingsAdapter` (standard library only) answers issuer search, filing history
  and XBRL concept queries from that store, and labels every answer with the snapshot
  revision and what was actually imported.

Importing a CIK is explicit. A CIK that was never imported is an error, not an empty list.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import io
import json
import re
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol, Self, TypedDict, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    PergamonError,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
)
from pergamon.primitive_utils import parse_datetime, primitive_id
from pergamon.primitives import Filing, Observation, Organization
from pergamon.providers.base import SourceAdapter

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

PROVIDER_ID = "edgar-snapshot"
DATASET_ID = "syncster-data/economic-data"
HF_ORIGIN = "https://huggingface.co"
DATASET_URL = f"{HF_ORIGIN}/datasets/{DATASET_ID}"
README_URL = f"{DATASET_URL}/blob/main/sec/README.md"
STORE_FILE = "public_filings.sqlite"
ENV_DIR = "PERGAMON_FILINGS_DIR"
FILL_HINT = "Fill it with pergamon-filings import --store <dir> --cik <cik>."
SCHEMA_VERSION = 1

LICENSE = (
    "U.S. Government public-domain data (SEC EDGAR bulk files) as re-hosted by "
    "syncster-data on Hugging Face; the dataset card declares license 'other'"
)
ATTRIBUTION = (
    "Source: U.S. Securities and Exchange Commission (EDGAR bulk data), re-hosted unchanged "
    "except for conversion to Parquet by syncster-data/economic-data on Hugging Face. "
    "Not affiliated with or endorsed by the SEC or syncster-data."
)
SNAPSHOT_NOTE = (
    "Copy of a public dataset snapshot, not a live SEC read. The dataset README says the "
    "submissions files are a snapshot at download time; the newest filing date present "
    "is reported so staleness can be judged."
)

PART_ROOTS: dict[str, str] = {
    "issuers": "sec/submissions/companies",
    "filings": "sec/submissions/filings",
    "facts": "sec/companyfacts/facts",
}
ISSUER_COLUMNS = (
    "name",
    "entityType",
    "sic",
    "sicDescription",
    "tickers",
    "exchanges",
    "stateOfIncorporation",
    "fiscalYearEnd",
    "category",
)
FILING_COLUMNS = (
    "accessionNumber",
    "filingDate",
    "reportDate",
    "act",
    "form",
    "fileNumber",
    "items",
    "size",
    "isXBRL",
    "isInlineXBRL",
    "primaryDocument",
    "primaryDocDescription",
)
FACT_COLUMNS = (
    "entity_name",
    "taxonomy",
    "tag",
    "label",
    "unit",
    "start",
    "end",
    "val",
    "accn",
    "fy",
    "fp",
    "form",
    "filed",
    "frame",
)
DEFAULT_MAX_BYTES = 200 * 1024 * 1024
_REVISION = re.compile(r"^[0-9a-f]{40}$")
_TAG = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,199}$")
_DATE = r"^\d{4}-\d{2}-\d{2}$"

# ------------------------------------------------------------------ contracts


def normalize_cik(value: str | int) -> int:
    text = str(value).strip()
    if not text.isdigit() or not 0 < int(text) <= 9_999_999_999:
        raise ValueError("cik must be a number of at most 10 digits, for example 320193")
    return int(text)


def padded(cik: int) -> str:
    return f"{cik:010d}"


class _CikOptions(BaseModel):
    cik: str = Field(min_length=1, max_length=10, description="SEC CIK, e.g. 320193.")

    @field_validator("cik")
    @classmethod
    def _cik(cls, value: str) -> str:
        return str(normalize_cik(value))


class IssuerSearchOptions(BaseModel):
    query: str | None = Field(
        default=None, min_length=2, max_length=120, description="Part of an issuer name."
    )
    cik: str | None = Field(default=None, min_length=1, max_length=10)
    ticker: str | None = Field(default=None, min_length=1, max_length=12)
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("cik")
    @classmethod
    def _cik(cls, value: str | None) -> str | None:
        return None if value is None else str(normalize_cik(value))

    @model_validator(mode="after")
    def _one_selector(self) -> Self:
        if sum(item is not None for item in (self.query, self.cik, self.ticker)) != 1:
            raise ValueError("give exactly one of query, cik or ticker")
        return self


class FilingHistoryOptions(_CikOptions):
    form: str | None = Field(default=None, max_length=40, description="Exact form, e.g. 10-K.")
    filed_from: str | None = Field(default=None, pattern=_DATE)
    filed_to: str | None = Field(default=None, pattern=_DATE)
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=100_000)

    @field_validator("form")
    @classmethod
    def _form(cls, value: str | None) -> str | None:
        return " ".join(value.split()).upper() or None if value else None


class XbrlConceptOptions(_CikOptions):
    concept: str = Field(max_length=200, description="XBRL tag, e.g. AccountsPayableCurrent.")
    taxonomy: Literal["us-gaap", "ifrs-full", "dei", "srt"] = "us-gaap"
    unit: str | None = Field(default=None, min_length=1, max_length=40, description="e.g. USD.")
    form: str | None = Field(default=None, max_length=40)
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0, le=100_000)

    @field_validator("concept")
    @classmethod
    def _concept(cls, value: str) -> str:
        if not _TAG.match(value):
            raise ValueError("concept must be an XBRL tag name such as AccountsPayableCurrent")
        return value

    @field_validator("form")
    @classmethod
    def _form(cls, value: str | None) -> str | None:
        return " ".join(value.split()).upper() or None if value else None


class Snapshot(BaseModel):
    dataset: str = DATASET_ID
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    last_modified: str | None = None
    retrieved_at: str
    license: str = LICENSE
    attribution: str = ATTRIBUTION
    note: str = SNAPSHOT_NOTE
    readme: str = README_URL


class PartInfo(BaseModel):
    path: str
    size: int = Field(ge=0)


class StoreError(PergamonError):
    status_code = 409
    code = "store_error"


# ---------------------------------------------------------------------- store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS issuers (
    cik INTEGER PRIMARY KEY, name TEXT NOT NULL, name_lc TEXT NOT NULL, entity_type TEXT,
    sic TEXT, sic_description TEXT, tickers TEXT NOT NULL, exchanges TEXT NOT NULL,
    state_of_incorporation TEXT, fiscal_year_end TEXT, category TEXT);
CREATE INDEX IF NOT EXISTS issuers_name ON issuers (name_lc);
CREATE TABLE IF NOT EXISTS filings (
    cik INTEGER NOT NULL, accession TEXT NOT NULL, filing_date TEXT, report_date TEXT,
    act TEXT, form TEXT, file_number TEXT, items TEXT, size TEXT, is_xbrl TEXT,
    is_inline_xbrl TEXT, primary_document TEXT, primary_doc_description TEXT);
CREATE INDEX IF NOT EXISTS filings_cik ON filings (cik, filing_date);
CREATE TABLE IF NOT EXISTS facts (
    cik INTEGER NOT NULL, entity_name TEXT, taxonomy TEXT NOT NULL, tag TEXT NOT NULL,
    label TEXT, unit TEXT, start TEXT, end TEXT, val TEXT, accn TEXT, fy TEXT, fp TEXT,
    form TEXT, filed TEXT, frame TEXT);
CREATE INDEX IF NOT EXISTS facts_concept ON facts (cik, taxonomy, tag, end);
CREATE TABLE IF NOT EXISTS imports (
    cik INTEGER NOT NULL, kind TEXT NOT NULL, rows INTEGER NOT NULL, scope TEXT NOT NULL,
    parts TEXT NOT NULL, imported_at TEXT NOT NULL, PRIMARY KEY (cik, kind));
CREATE TABLE IF NOT EXISTS part_index (
    kind TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, rows INTEGER NOT NULL,
    min_cik INTEGER NOT NULL, max_cik INTEGER NOT NULL, PRIMARY KEY (kind, path));
"""


Record = dict[str, str | None]
SqlArg = str | int


class Row(dict[str, str | int | None]):
    """One SQLite row with typed accessors, so no untyped value leaves the store."""

    def text(self, key: str) -> str | None:
        value = self.get(key)
        return value if isinstance(value, str) else None

    def integer(self, key: str) -> int:
        value = self.get(key)
        if not isinstance(value, int):
            raise StoreError(f"Store row has no integer {key}; re-create the store")
        return value


class ImportRecord(TypedDict):
    rows: int
    scope: dict[str, JsonValue]
    parts: list[str]
    imported_at: str


def _cell(value: object) -> str | int | None:
    return value if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def tags_in_scope(scope: dict[str, JsonValue]) -> list[str] | None:
    """The tag filter an import was made with, or None when it was not filtered."""
    tags = scope.get("tags")
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else None


class FilingsStore:
    """SQLite store pinned to one dataset revision. Every write is one transaction."""

    def __init__(self, path: Path, *, create: bool) -> None:
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path)
            self._db.executescript(_SCHEMA)
        else:
            if not path.is_file():
                raise ProviderNotConfigured(f"No filings store found. {FILL_HINT}")
            self._db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        version = self.meta("schema_version")
        if create and version is None:
            with self._db:
                self._put_meta("schema_version", SCHEMA_VERSION)
        elif version != SCHEMA_VERSION:
            self.close()
            raise StoreError("The filings store was made by an incompatible version; re-create it")

    def close(self) -> None:
        self._db.close()

    def commit(self) -> None:
        self._db.commit()

    # internal helpers
    def _query(self, sql: str, args: Sequence[SqlArg] = ()) -> list[Row]:
        cursor = self._db.execute(sql, args)
        names = [column[0] for column in cursor.description]
        return [Row(zip(names, map(_cell, values), strict=True)) for values in cursor.fetchall()]

    def _count(self, sql: str, args: Sequence[SqlArg] = ()) -> int:
        row = self._db.execute(sql, args).fetchone()
        return row[0] if row and isinstance(row[0], int) else 0

    def _put_meta(self, key: str, value: JsonValue) -> None:
        self._db.execute(
            "INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # meta
    def set_meta(self, key: str, value: JsonValue) -> None:
        with self._db:
            self._put_meta(key, value)

    def meta(self, key: str) -> JsonValue:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return cast(JsonValue, json.loads(row[0])) if row else None

    def snapshot(self) -> Snapshot:
        raw = self.meta("snapshot")
        if not isinstance(raw, dict):
            raise StoreError("The filings store has no snapshot metadata; re-create it")
        return Snapshot.model_validate(raw)

    def bind(self, snapshot: Snapshot) -> None:
        """Pin the store to one revision. A different revision needs a new store."""
        current = self.meta("snapshot")
        held = current.get("revision") if isinstance(current, dict) else None
        if held is not None and held != snapshot.revision:
            raise StoreError(
                f"The store holds revision {held}; the dataset is now at {snapshot.revision}. "
                "Use a new --store directory so snapshots are not mixed."
            )
        self.set_meta("snapshot", cast(JsonValue, snapshot.model_dump()))

    # writes
    def add_issuers(self, rows: Iterable[Record], scope: dict[str, JsonValue]) -> int:
        """Upsert issuer rows and note the import scope in one transaction."""
        count = 0
        with self._db:
            for row in rows:
                name = row.get("name") or ""
                self._db.execute(
                    "INSERT OR REPLACE INTO issuers VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        int(str(row["cik"])),
                        name,
                        name.lower(),
                        row.get("entityType"),
                        row.get("sic"),
                        row.get("sicDescription"),
                        row.get("tickers") or "[]",
                        row.get("exchanges") or "[]",
                        row.get("stateOfIncorporation"),
                        row.get("fiscalYearEnd"),
                        row.get("category"),
                    ),
                )
                count += 1
            scopes = self.meta("issuer_scopes")
            known: list[JsonValue] = scopes if isinstance(scopes, list) else []
            if scope not in known:
                known.append(scope)
            self._put_meta("issuer_scopes", known)
        return count

    def _record(
        self, cik: int, kind: str, rows: int, scope: dict[str, JsonValue], parts: list[str]
    ) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO imports VALUES (?,?,?,?,?,?)",
            (
                cik,
                kind,
                rows,
                json.dumps(scope),
                json.dumps(parts),
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )

    def record_import(
        self, cik: int, kind: str, rows: int, scope: dict[str, JsonValue], parts: list[str]
    ) -> None:
        with self._db:
            self._record(cik, kind, rows, scope, parts)

    def replace_rows(
        self,
        kind: Literal["filings", "facts"],
        cik: int,
        rows: list[Record],
        *,
        scope: dict[str, JsonValue],
        parts: list[str],
    ) -> None:
        """Swap a CIK's rows and their import record atomically; a failure keeps the old pair."""
        columns = FILING_COLUMNS if kind == "filings" else FACT_COLUMNS
        marks = ",".join("?" * (len(columns) + 1))
        with self._db:
            self._db.execute(f"DELETE FROM {kind} WHERE cik = ?", (cik,))
            self._db.executemany(
                f"INSERT INTO {kind} VALUES ({marks})",
                [(cik, *(row.get(c) for c in columns)) for row in rows],
            )
            self._record(cik, kind, len(rows), scope, parts)

    def clear_import(self, kind: Literal["filings", "facts"], cik: int) -> None:
        """Forget a CIK's rows and record, so an import that found nothing leaves nothing behind."""
        with self._db:
            self._db.execute(f"DELETE FROM {kind} WHERE cik = ?", (cik,))
            self._db.execute("DELETE FROM imports WHERE cik = ? AND kind = ?", (cik, kind))

    def add_index(self, kind: str, rows: list[tuple[str, int, int, int, int]]) -> None:
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO part_index VALUES (?,?,?,?,?,?)",
                [(kind, *row) for row in rows],
            )

    def mark_index_complete(self, kind: str, parts: int) -> None:
        self.set_meta(f"index_complete_{kind}", parts)

    # reads
    def indexed_paths(self, kind: str) -> set[str]:
        rows = self._query("SELECT path FROM part_index WHERE kind = ?", (kind,))
        return {path for row in rows if (path := row.text("path"))}

    def index_complete(self, kind: str, parts: int) -> bool:
        return self.meta(f"index_complete_{kind}") == parts

    def parts_for(self, kind: str, cik: int) -> list[str]:
        rows = self._query(
            "SELECT path FROM part_index WHERE kind = ? AND min_cik <= ? AND max_cik >= ? "
            "ORDER BY path",
            (kind, cik, cik),
        )
        return [path for row in rows if (path := row.text("path"))]

    def import_record(self, cik: int, kind: str) -> ImportRecord | None:
        """The record for a CIK, only if the rows actually in the table still match it."""
        found = self._query("SELECT * FROM imports WHERE cik = ? AND kind = ?", (cik, kind))
        if not found:
            return None
        row = found[0]
        scope = json.loads(row.text("scope") or "{}")
        parts = json.loads(row.text("parts") or "[]")
        record = ImportRecord(
            rows=row.integer("rows"),
            scope=cast(dict[str, JsonValue], scope) if isinstance(scope, dict) else {},
            parts=[p for p in parts if isinstance(p, str)] if isinstance(parts, list) else [],
            imported_at=row.text("imported_at") or "",
        )
        if kind in ("filings", "facts"):
            held = self._count(f"SELECT COUNT(*) FROM {kind} WHERE cik = ?", (cik,))
            if held != record["rows"]:
                raise StoreError(
                    f"The store is inconsistent for CIK {cik} {kind}: its import record says "
                    f"{record['rows']} rows but {held} are present. Re-import the CIK."
                )
        return record

    def issuer_count(self) -> int:
        return self._count("SELECT COUNT(*) FROM issuers")

    def issuers(
        self, *, query: str | None, cik: int | None, ticker: str | None, limit: int
    ) -> tuple[int, list[Row]]:
        args: tuple[SqlArg, ...]
        if cik is not None:
            sql, args = "WHERE cik = ?", (cik,)
        elif ticker is not None:
            sql, args = "WHERE tickers LIKE ? ESCAPE '\\'", (f'%"{_like(ticker.upper())}"%',)
        else:
            sql, args = "WHERE name_lc LIKE ? ESCAPE '\\'", (f"%{_like((query or '').lower())}%",)
        total = self._count(f"SELECT COUNT(*) FROM issuers {sql}", args)
        rows = self._query(f"SELECT * FROM issuers {sql} ORDER BY name_lc LIMIT ?", (*args, limit))
        return total, rows

    def filing_filter(
        self, cik: int, form: str | None, filed_from: str | None, filed_to: str | None
    ) -> tuple[str, list[SqlArg]]:
        sql: str = "WHERE cik = ?"
        args: list[SqlArg] = [cik]
        if form:
            sql, args = sql + " AND UPPER(form) = ?", [*args, form]
        if filed_from:
            sql, args = sql + " AND filing_date >= ?", [*args, filed_from]
        if filed_to:
            sql, args = sql + " AND filing_date <= ?", [*args, filed_to]
        return sql, args

    def filing_page(
        self, sql: str, args: list[SqlArg], limit: int, offset: int
    ) -> tuple[int, list[Row]]:
        total = self._count(f"SELECT COUNT(*) FROM filings {sql}", args)
        rows = self._query(
            f"SELECT * FROM filings {sql} ORDER BY filing_date DESC, accession DESC "
            "LIMIT ? OFFSET ?",
            [*args, limit, offset],
        )
        return total, rows

    def fact_page(self, options: XbrlConceptOptions) -> tuple[int, list[Row]]:
        sql = "WHERE cik = ? AND taxonomy = ? AND tag = ?"
        args: list[SqlArg] = [int(options.cik), options.taxonomy, options.concept]
        if options.unit:
            sql, args = sql + " AND unit = ?", [*args, options.unit]
        if options.form:
            sql, args = sql + " AND UPPER(form) = ?", [*args, options.form]
        total = self._count(f"SELECT COUNT(*) FROM facts {sql}", args)
        rows = self._query(
            f"SELECT * FROM facts {sql} ORDER BY end DESC, filed DESC, accn DESC LIMIT ? OFFSET ?",
            [*args, options.limit, options.offset],
        )
        return total, rows

    def newest(self, table: Literal["filings", "facts"], column: str, cik: int) -> str | None:
        rows = self._query(f"SELECT MAX({column}) AS newest FROM {table} WHERE cik = ?", (cik,))
        return rows[0].text("newest") or None if rows else None

    def summary(self) -> dict[str, JsonValue]:
        counts: dict[str, JsonValue] = {
            table: self._count(f"SELECT COUNT(*) FROM {table}")
            for table in ("issuers", "filings", "facts")
        }
        imports = self._query("SELECT cik, kind, rows FROM imports ORDER BY cik, kind")
        listed: list[JsonValue] = [
            {"cik": r.integer("cik"), "kind": r.text("kind"), "rows": r.integer("rows")}
            for r in imports
        ]
        return {
            "snapshot": cast(JsonValue, self.snapshot().model_dump()),
            "rows": counts,
            "imports": listed,
        }


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# -------------------------------------------------------------------- adapter


def _json_list(value: str | None) -> list[JsonValue]:
    try:
        parsed = json.loads(value or "[]")
    except ValueError:
        return []
    return cast(list[JsonValue], parsed) if isinstance(parsed, list) else []


def _number(text: str | None) -> JsonValue:
    if text is None:
        return None
    try:
        return int(text) if re.fullmatch(r"-?\d+", text) else float(text)
    except ValueError:
        return text


def _flag(text: str | None) -> bool | None:
    return None if text in (None, "") else text in ("1", "true", "True")


def filing_document_url(cik: int, accession: str, document: str | None) -> str | None:
    """Reference link to the filing document. Shown to the reader and never fetched here."""
    if not document or not accession:
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{document}"


class PublicFilingsAdapter(SourceAdapter):
    """Issuer search, filing history and XBRL concepts from a local snapshot store."""

    provider_id = PROVIDER_ID
    # A local import can replace the covered issuers or tags between reads.
    cacheable = False

    def __init__(self, data_dir: Path | None = None) -> None:
        self._data_dir = data_dir
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=PROVIDER_ID,
            name="SEC EDGAR snapshot (independent)",
            description=(
                "Issuer search, complete filing history and XBRL concept facts from an "
                "independent snapshot of SEC filings on Hugging Face "
                "(syncster-data/economic-data). Reads a local store filled by "
                "pergamon-filings; makes no request to SEC.gov and is not live SEC data."
            ),
            homepage=DATASET_URL,
            license=LICENSE,
            attribution=ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="issuers.search",
                    summary=(
                        "Find imported SEC issuers by name, ticker or CIK. Covers only issuers "
                        "imported into the store; the answer says how many that is."
                    ),
                    input_model=IssuerSearchOptions,
                ),
                CapabilityDescriptor(
                    id="filings.history",
                    summary=(
                        "List every imported filing for a CIK, newest first, including old ones, "
                        "with optional form and filing-date filters and offset paging."
                    ),
                    input_model=FilingHistoryOptions,
                ),
                CapabilityDescriptor(
                    id="financials.concept",
                    summary=(
                        "List the XBRL facts a CIK reported for one taxonomy concept and unit, "
                        "newest period first. One Observation per fact, linked to its filing."
                    ),
                    input_model=XbrlConceptOptions,
                ),
            ),
        )

    def check_configuration(self) -> None:
        if self._data_dir is None:
            raise ProviderNotConfigured(
                f"edgar-snapshot needs {ENV_DIR} set to a directory holding {STORE_FILE}. "
                f"{FILL_HINT}"
            )
        if not (self._data_dir / STORE_FILE).is_file():
            raise ProviderNotConfigured(
                f"No {STORE_FILE} was found in the directory named by {ENV_DIR}. {FILL_HINT}"
            )

    def primitive_capabilities(self) -> set[str]:
        return {"issuers.search", "filings.history", "financials.concept"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        self.check_configuration()
        if capability_id == "issuers.search":
            run = self._issuers
        elif capability_id == "filings.history":
            run = self._filings
        elif capability_id == "financials.concept":
            run = self._concept
        else:
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await asyncio.to_thread(run, options)

    def _open(self) -> FilingsStore:
        if self._data_dir is None:
            self.check_configuration()
            raise AssertionError("unreachable: check_configuration raises without a directory")
        return FilingsStore(self._data_dir / STORE_FILE, create=False)

    @staticmethod
    def _provenance(snapshot: Snapshot, paths: Sequence[str], root: str) -> list[str]:
        base = f"{DATASET_URL}/blob/{snapshot.revision}/"
        urls = [f"{DATASET_URL}/tree/{snapshot.revision}/{root}", snapshot.readme]
        return urls + [base + path for path in paths]

    @staticmethod
    def _require(store: FilingsStore, cik: int, kind: str, label: str) -> ImportRecord:
        record = store.import_record(cik, kind)
        if record is None:
            raise ResourceNotFound(
                f"CIK {cik} has no {label} in this store, so nothing can be said about it "
                "(this is not evidence that none exist). Import it with "
                f"pergamon-filings import --store <dir> --cik {cik}.",
                details={"cik": padded(cik), "missing": kind},
            )
        return record

    def _issuers(self, raw: BaseModel) -> AdapterResult:
        options = cast(IssuerSearchOptions, raw)
        store = self._open()
        try:
            snapshot = store.snapshot()
            total, rows = store.issuers(
                query=options.query,
                cik=int(options.cik) if options.cik else None,
                ticker=options.ticker,
                limit=options.limit,
            )
            imported = store.issuer_count()
            scopes = store.meta("issuer_scopes")
        finally:
            store.close()
        coverage: dict[str, JsonValue] = {
            "scope": "issuers imported into this store only, not every SEC registrant",
            "issuers_in_store": imported,
            "import_scopes": scopes if isinstance(scopes, list) else [],
        }
        if not rows:
            raise ResourceNotFound(
                f"No imported issuer matches; the store holds {imported} issuers. Import more "
                "with pergamon-filings issuers --name <text> or import --cik <cik>.",
                details=coverage,
            )
        issuers = [self._issuer_row(row) for row in rows]
        return AdapterResult(
            data={
                "limitations": f"Only imported issuers in independent snapshot {snapshot.revision}."
                " No live SEC check.",
                "issuers": list[JsonValue](issuers),
                "count": len(issuers),
                "total": total,
                "coverage": coverage,
                "snapshot": cast(JsonValue, snapshot.model_dump()),
            },
            source_urls=self._provenance(snapshot, [], PART_ROOTS["issuers"]),
            primitives=[self._organization(snapshot, row) for row in rows],
            license=LICENSE,
            attribution=ATTRIBUTION,
        )

    @staticmethod
    def _issuer_row(row: Row) -> dict[str, JsonValue]:
        return {
            "cik": padded(row.integer("cik")),
            "name": row.text("name"),
            "entity_type": row.text("entity_type") or None,
            "sic": row.text("sic") or None,
            "sic_description": row.text("sic_description") or None,
            "tickers": _json_list(row.text("tickers")),
            "exchanges": _json_list(row.text("exchanges")),
            "state_of_incorporation": row.text("state_of_incorporation") or None,
            "fiscal_year_end": row.text("fiscal_year_end") or None,
            "category": row.text("category") or None,
        }

    @staticmethod
    def _organization(snapshot: Snapshot, row: Row) -> Organization:
        cik = padded(row.integer("cik"))
        tickers = [t for t in _json_list(row.text("tickers")) if isinstance(t, str)]
        name = row.text("name") or ""
        identifiers = {"cik": cik}
        if tickers:
            identifiers["ticker"] = tickers[0]
        return Organization(
            id=primitive_id(PROVIDER_ID, cik),
            provider=PROVIDER_ID,
            title=name,
            summary=f"{name}, CIK {cik}" + (f", {', '.join(tickers)}" if tickers else ""),
            identifiers=identifiers,
            labels=tickers,
            name=name,
            legal_name=name,
            industry=row.text("sic_description") or None,
            jurisdiction=row.text("state_of_incorporation") or None,
            attributes={"snapshot_revision": snapshot.revision},
        )

    def _filings(self, raw: BaseModel) -> AdapterResult:
        options = cast(FilingHistoryOptions, raw)
        cik = int(options.cik)
        store = self._open()
        try:
            snapshot = store.snapshot()
            record = self._require(store, cik, "filings", "filing history")
            issuer = store.issuers(query=None, cik=cik, ticker=None, limit=1)[1]
            sql, args = store.filing_filter(cik, options.form, options.filed_from, options.filed_to)
            total, rows = store.filing_page(sql, args, options.limit, options.offset)
            newest = store.newest("filings", "filing_date", cik)
        finally:
            store.close()
        name = issuer[0].text("name") if issuer else None
        filings = [self._filing_row(cik, row) for row in rows]
        end = options.offset + len(filings)
        return AdapterResult(
            data={
                "company": {"cik": padded(cik), "name": name},
                "limitations": f"Independent snapshot {snapshot.revision}. Newest filing for "
                f"this issuer in the store dated {newest or 'unknown'}. No live SEC check.",
                "filings": list[JsonValue](filings),
                "count": len(filings),
                "total": total,
                "offset": options.offset,
                "limit": options.limit,
                "coverage": {
                    "scope": "every filing the snapshot holds for this CIK",
                    "complete": True,
                    "filings_imported": record["rows"],
                    "newest_filing_date_in_snapshot": newest,
                    "imported_at": record["imported_at"],
                },
                "snapshot": cast(JsonValue, snapshot.model_dump()),
            },
            source_urls=self._provenance(snapshot, record["parts"], PART_ROOTS["filings"]),
            page=Page(total=total, next_cursor=str(end) if end < total else None),
            primitives=[self._filing_primitive(cik, name, f) for f in filings],
            license=LICENSE,
            attribution=ATTRIBUTION,
        )

    @staticmethod
    def _filing_row(cik: int, row: Row) -> dict[str, JsonValue]:
        accession = row.text("accession") or ""
        return {
            "accession_number": accession,
            "form": row.text("form") or None,
            "filing_date": row.text("filing_date") or None,
            "report_date": row.text("report_date") or None,
            "primary_document": row.text("primary_document") or None,
            "primary_doc_description": row.text("primary_doc_description") or None,
            "items": row.text("items") or None,
            "is_xbrl": _flag(row.text("is_xbrl")),
            "is_inline_xbrl": _flag(row.text("is_inline_xbrl")),
            "document_url": filing_document_url(cik, accession, row.text("primary_document")),
        }

    @staticmethod
    def _filing_primitive(cik: int, name: str | None, item: dict[str, JsonValue]) -> Filing:
        accession = str(item["accession_number"])
        form = _opt_str(item["form"])
        entity = name or f"CIK {padded(cik)}"
        return Filing(
            id=primitive_id(PROVIDER_ID, "filing", accession),
            provider=PROVIDER_ID,
            title=f"{entity} {form or 'filing'} {item['filing_date'] or ''}".strip(),
            url=_opt_str(item["document_url"]),
            identifiers={"cik": padded(cik), "accession_number": accession},
            labels=[form] if form else [],
            published_at=parse_datetime(item["filing_date"]),
            entity_name=entity,
            form_type=form,
            filed_at=parse_datetime(item["filing_date"]),
            period_end=parse_datetime(item["report_date"]),
            accession_number=accession,
        )

    def _concept(self, raw: BaseModel) -> AdapterResult:
        options = cast(XbrlConceptOptions, raw)
        cik = int(options.cik)
        store = self._open()
        try:
            snapshot = store.snapshot()
            record = self._require(store, cik, "facts", "XBRL facts")
            tags = tags_in_scope(record["scope"])
            if tags is not None and options.concept not in tags:
                raise ResourceNotFound(
                    f"CIK {cik} was imported with a tag filter that excludes "
                    f"{options.concept}; re-import without --tag or with it.",
                    details={"imported_tags": list[JsonValue](tags)},
                )
            total, rows = store.fact_page(options)
            newest = store.newest("facts", "filed", cik)
            issuer = store.issuers(query=None, cik=cik, ticker=None, limit=1)[1]
        finally:
            store.close()
        if total == 0:
            raise ResourceNotFound(
                f"CIK {cik} has no {options.taxonomy}:{options.concept} facts"
                + (f" in {options.unit}" if options.unit else "")
                + " in the imported snapshot.",
                details={"facts_imported": record["rows"], "complete": tags is None},
            )
        name = (issuer[0].text("name") if issuer else None) or rows[0].text("entity_name") or ""
        facts = [self._fact_row(row) for row in rows]
        end = options.offset + len(facts)
        coverage: dict[str, JsonValue] = {
            "scope": (
                "every fact the snapshot holds for this CIK"
                if tags is None
                else "only facts for the tags listed at import, not every fact the snapshot holds"
            ),
            "complete": tags is None,
            "imported_tags": list[JsonValue](tags) if tags is not None else None,
            "facts_imported": record["rows"],
            "newest_filed_date_in_snapshot": newest,
            "imported_at": record["imported_at"],
        }
        return AdapterResult(
            data={
                "concept": {
                    "cik": padded(cik),
                    "entity_name": name,
                    "taxonomy": options.taxonomy,
                    "tag": options.concept,
                    "label": rows[0].text("label"),
                },
                "limitations": f"Independent snapshot {snapshot.revision}. Newest filing behind "
                f"imported facts for this issuer dated {newest or 'unknown'}. No live SEC check. "
                f"Scope covers {coverage['scope']}.",
                "facts": list[JsonValue](facts),
                "count": len(facts),
                "total": total,
                "offset": options.offset,
                "limit": options.limit,
                "coverage": coverage,
                "snapshot": cast(JsonValue, snapshot.model_dump()),
            },
            source_urls=self._provenance(snapshot, record["parts"], PART_ROOTS["facts"]),
            page=Page(total=total, next_cursor=str(end) if end < total else None),
            primitives=[self._observation(cik, name, options, f) for f in facts],
            license=LICENSE,
            attribution=ATTRIBUTION,
        )

    @staticmethod
    def _fact_row(row: Row) -> dict[str, JsonValue]:
        return {
            "value": _number(row.text("val")),
            "unit": row.text("unit"),
            "start": row.text("start") or None,
            "end": row.text("end") or None,
            "accession_number": row.text("accn") or None,
            "filing_fiscal_year": _number(row.text("fy")),
            "filing_fiscal_period": row.text("fp") or None,
            "form": row.text("form") or None,
            "filed": row.text("filed") or None,
            "frame": row.text("frame") or None,
        }

    @staticmethod
    def _observation(
        cik: int, name: str, options: XbrlConceptOptions, fact: dict[str, JsonValue]
    ) -> Observation:
        metric = f"{options.taxonomy}:{options.concept}"
        accession = _opt_str(fact["accession_number"])
        form = _opt_str(fact["form"])
        dimensions = {k: v for k, v in fact.items() if v is not None and k not in ("value", "unit")}
        return Observation(
            id=primitive_id(
                PROVIDER_ID,
                "fact",
                cik,
                metric,
                fact["unit"],
                fact["start"],
                fact["end"],
                accession,
            ),
            provider=PROVIDER_ID,
            title=f"{name} {options.concept}",
            summary=f"{name} {metric}: {fact['value']} {fact['unit']} for period ending "
            f"{fact['end']}" + (f", reported in {form}" if form else ""),
            identifiers={"cik": padded(cik), "concept": metric}
            | ({"accession_number": accession} if accession else {}),
            labels=[form] if form else [],
            published_at=parse_datetime(fact["filed"]),
            metric=metric,
            value=fact["value"],
            unit=_opt_str(fact["unit"]),
            observed_at=parse_datetime(fact["end"]),
            dimensions=dimensions,
        )


def _opt_str(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


# ------------------------------------------------------------------- importer


class ImportBudgetExceeded(PergamonError):
    status_code = 413
    code = "import_budget_exceeded"


class ArrowScalar(Protocol):
    def as_py(self) -> object: ...


class ArrowArray(Protocol):
    """A pyarrow Array or ChunkedArray; only ever passed back into pyarrow."""


class ArrowTable(Protocol):
    def column(self, name: str | int) -> ArrowArray: ...

    def filter(self, mask: ArrowArray) -> ArrowTable: ...

    def to_pylist(self) -> list[Record]: ...


class ParquetMetadata(Protocol):
    num_rows: int


class ParquetFileLike(Protocol):
    metadata: ParquetMetadata

    def read(self, columns: list[str]) -> ArrowTable: ...


class ArrowMinMax(Protocol):
    def __getitem__(self, key: str) -> ArrowScalar: ...


class PyArrowModule(Protocol):
    def array(self, values: Sequence[str]) -> ArrowArray: ...

    def int64(self) -> object: ...

    def PythonFile(self, handle: io.RawIOBase, mode: str) -> object: ...  # noqa: N802


class PyArrowParquet(Protocol):
    def ParquetFile(self, source: object) -> ParquetFileLike: ...  # noqa: N802


class PyArrowCompute(Protocol):
    def is_in(self, values: ArrowArray, *, value_set: ArrowArray) -> ArrowArray: ...

    def cast(self, values: ArrowArray, target: object) -> ArrowArray: ...

    def min_max(self, values: ArrowArray) -> ArrowMinMax: ...

    def any(self, values: ArrowArray) -> ArrowScalar: ...

    def and_(self, left: ArrowArray, right: ArrowArray) -> ArrowArray: ...

    def or_(self, left: ArrowArray, right: ArrowArray) -> ArrowArray: ...

    def utf8_lower(self, values: ArrowArray) -> ArrowArray: ...

    def match_substring(self, values: ArrowArray, pattern: str) -> ArrowArray: ...


class Arrow(NamedTuple):
    pa: PyArrowModule
    pq: PyArrowParquet
    pc: PyArrowCompute


RowFilter = Callable[[ParquetFileLike], ArrowArray]


def _arrow() -> Arrow:
    """Load pyarrow lazily; typed through the protocols above so mypy never needs its stubs."""
    try:
        return Arrow(
            cast(PyArrowModule, importlib.import_module("pyarrow")),
            cast(PyArrowParquet, importlib.import_module("pyarrow.parquet")),
            cast(PyArrowCompute, importlib.import_module("pyarrow.compute")),
        )
    except ImportError as exc:
        raise ProviderNotConfigured(
            "Importing needs pyarrow to read the dataset's zstd Parquet files. Install the "
            "optional extra, or run with `uv run --with pyarrow`."
        ) from exc


def _as_int(scalar: ArrowScalar) -> int:
    value = scalar.as_py()
    if not isinstance(value, int):
        raise UpstreamError("A Parquet part has a cik column that is not numeric")
    return value


def _allowed_host(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and (
        host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))
    )


class _RemoteParquet(io.RawIOBase):
    """Seekable read-only file over HTTP range requests, with a one-block read-ahead."""

    BLOCK = 32 * 1024

    def __init__(self, source: SnapshotReader, url: str, size: int, tail: bytes) -> None:
        self._source, self._url, self.size = source, url, size
        self._pos = 0
        self._blocks: list[tuple[int, bytes]] = [(size - len(tail), tail)]

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self._pos = {0: offset, 1: self._pos + offset, 2: self.size + offset}[whence]
        return self._pos

    def readinto(self, buffer: WriteableBuffer) -> int:
        view = memoryview(buffer).cast("B")
        want = min(len(view), self.size - self._pos)
        if want <= 0:
            return 0
        end = self._pos + want
        for start, data in self._blocks:
            if start <= self._pos and end <= start + len(data):
                view[:want] = data[self._pos - start : end - start]
                self._pos = end
                return want
        stop = min(self.size, max(end, self._pos + self.BLOCK))
        data = self._source.fetch(self._url, self._pos, stop - 1)
        self._blocks = [*self._blocks[:1], (self._pos, data)]
        view[:want] = data[:want]
        self._pos = end
        return want


class SnapshotReader:
    """Reads one pinned dataset revision over HTTP. Counts requests and bytes."""

    def __init__(
        self, client: httpx.Client | None = None, *, max_bytes: int = DEFAULT_MAX_BYTES
    ) -> None:
        self._client = client or httpx.Client(timeout=60.0)
        self.max_bytes = max_bytes
        self.requests = 0
        self.bytes = 0
        self._lock = threading.Lock()

    def _get(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        if not _allowed_host(url):
            raise UpstreamError(f"Refusing to read from {urlsplit(url).hostname}")
        with self._lock:
            if self.bytes > self.max_bytes:
                raise ImportBudgetExceeded(
                    f"Transfer budget of {self.max_bytes} bytes reached; raise --max-mb to go on."
                )
            self.requests += 1
        try:
            response = self._client.get(url, follow_redirects=False, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Hugging Face request failed: {type(exc).__name__}") from exc
        with self._lock:
            self.bytes += len(response.content)
        return response

    def _json(self, url: str) -> JsonValue:
        response = self._get(url)
        if response.status_code != 200:
            raise UpstreamError(
                f"Hugging Face answered {response.status_code} for {urlsplit(url).path}",
                upstream_status=response.status_code,
            )
        return cast(JsonValue, response.json())

    def snapshot(self) -> Snapshot:
        info = self._json(
            f"{HF_ORIGIN}/api/datasets/{DATASET_ID}?expand%5B%5D=sha&expand%5B%5D=lastModified"
        )
        revision = info.get("sha") if isinstance(info, dict) else None
        if not isinstance(info, dict) or not isinstance(revision, str):
            raise UpstreamError("Hugging Face did not return a dataset revision")
        if not _REVISION.match(revision):
            raise UpstreamError("Hugging Face returned a malformed dataset revision")
        modified = info.get("lastModified")
        return Snapshot(
            revision=revision,
            last_modified=modified if isinstance(modified, str) else None,
            retrieved_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    def parts(self, revision: str, kind: str) -> list[PartInfo]:
        root = PART_ROOTS[kind]
        entries = self._json(f"{HF_ORIGIN}/api/datasets/{DATASET_ID}/tree/{revision}/{root}")
        parts: list[PartInfo] = []
        for item in entries if isinstance(entries, list) else []:
            if not isinstance(item, dict) or item.get("type") != "file":
                continue
            path, size = item.get("path"), item.get("size")
            if isinstance(path, str) and path.endswith(".parquet") and isinstance(size, int):
                parts.append(PartInfo(path=path, size=size))
        if not parts:
            raise UpstreamError(f"No Parquet parts under {root} at revision {revision}")
        return sorted(parts, key=lambda part: part.path)

    def fetch(self, url: str, first: int, last: int) -> bytes:
        response = self._get(url, {"Range": f"bytes={first}-{last}"})
        if response.status_code != 206:
            raise UpstreamError(f"Range read answered {response.status_code}")
        return response.content

    def open(self, revision: str, path: str) -> ParquetFileLike:
        """Open one Parquet part as a pyarrow ParquetFile without downloading the file."""
        arrow = _arrow()
        response = self._get(f"{DATASET_URL}/resolve/{revision}/{path}")
        if response.status_code in (301, 302, 307, 308):
            url = response.headers["location"]
        elif response.status_code == 200:
            url = f"{DATASET_URL}/resolve/{revision}/{path}"
        else:
            raise UpstreamError(f"Part {path} answered {response.status_code}")
        tail = self._get(url, {"Range": "bytes=-65536"})
        if tail.status_code != 206:
            raise UpstreamError(f"Part {path} did not honour range reads")
        size = int(tail.headers["content-range"].rsplit("/", 1)[1])
        remote = _RemoteParquet(self, url, size, tail.content)
        return arrow.pq.ParquetFile(arrow.pa.PythonFile(remote, "r"))


class FilingsImporter:
    """Copies the rows of chosen CIKs from the public dataset into a `FilingsStore`."""

    def __init__(self, store: FilingsStore, reader: SnapshotReader, *, workers: int = 6) -> None:
        self.store, self.reader, self.workers = store, reader, workers
        self.snapshot = reader.snapshot()
        store.bind(self.snapshot)

    # index of numeric CIK ranges per part, built once per revision from the cik column
    def ensure_index(self, kind: Literal["filings", "facts"]) -> int:
        parts = self.reader.parts(self.snapshot.revision, kind)
        if self.store.index_complete(kind, len(parts)):
            return 0
        known = self.store.indexed_paths(kind)
        todo = [part for part in parts if part.path not in known]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for batch in _batches(todo, self.workers * 4):
                self.store.add_index(kind, list(pool.map(self._probe, batch)))
        self.store.mark_index_complete(kind, len(parts))
        return len(todo)

    def _probe(self, part: PartInfo) -> tuple[str, int, int, int, int]:
        arrow = _arrow()
        parquet = self.reader.open(self.snapshot.revision, part.path)
        ciks = arrow.pc.cast(parquet.read(["cik"]).column(0), arrow.pa.int64())
        low_high = arrow.pc.min_max(ciks)
        return (
            part.path,
            part.size,
            parquet.metadata.num_rows,
            _as_int(low_high["min"]),
            _as_int(low_high["max"]),
        )

    def _select(
        self,
        path: str,
        ciks: Sequence[int],
        columns: Sequence[str],
        extra: RowFilter | None = None,
    ) -> list[Record]:
        arrow = _arrow()
        parquet = self.reader.open(self.snapshot.revision, path)
        wanted = arrow.pa.array([*(str(c) for c in ciks), *(padded(c) for c in ciks)])
        mask = arrow.pc.is_in(parquet.read(["cik"]).column(0), value_set=wanted)
        if extra is not None:
            mask = arrow.pc.and_(mask, extra(parquet))
        if not arrow.pc.any(mask).as_py():
            return []
        return parquet.read(["cik", *columns]).filter(mask).to_pylist()

    def import_issuers(
        self, *, ciks: Sequence[int] = (), names: Sequence[str] = ()
    ) -> dict[str, JsonValue]:
        """Copy issuer rows for given CIKs and/or names (case-insensitive substring)."""
        parts = self.reader.parts(self.snapshot.revision, "issuers")
        found: dict[int, Record] = {}
        for part in parts:
            for row in self._select_issuers(part.path, ciks, [name.lower() for name in names]):
                found[int(row["cik"] or 0)] = row
        scope: dict[str, JsonValue] = {
            "ciks": [padded(c) for c in ciks],
            "names": list[JsonValue](names),
            "parts_scanned": len(parts),
            "issuers": len(found),
        }
        self.store.add_issuers(found.values(), scope)
        return {
            "issuers": len(found),
            "parts_scanned": len(parts),
            "found_ciks": list[JsonValue](sorted(found)),
        }

    def _select_issuers(self, path: str, ciks: Sequence[int], names: Sequence[str]) -> list[Record]:
        """Names need a pass over the name column; CIK-only reads the name only on a hit."""
        arrow = _arrow()
        parquet = self.reader.open(self.snapshot.revision, path)
        cik_mask = arrow.pc.is_in(
            parquet.read(["cik"]).column(0),
            value_set=arrow.pa.array([padded(c) for c in ciks] or [""]),
        )
        if not names and not arrow.pc.any(cik_mask).as_py():
            return []
        table = parquet.read(["cik", *ISSUER_COLUMNS])
        mask = cik_mask
        lowered = arrow.pc.utf8_lower(table.column("name"))
        for text in names:
            mask = arrow.pc.or_(mask, arrow.pc.match_substring(lowered, text))
        return table.filter(mask).to_pylist()

    def _collect(
        self,
        kind: Literal["filings", "facts"],
        cik: int,
        columns: Sequence[str],
        extra: RowFilter | None = None,
    ) -> tuple[list[Record], list[str]]:
        """Rows for one CIK from the candidate parts, and the parts that actually held rows."""
        self.ensure_index(kind)
        rows: list[Record] = []
        hits: list[str] = []
        for path in self.store.parts_for(kind, cik):
            found = [
                r for r in self._select(path, [cik], columns, extra) if int(str(r["cik"])) == cik
            ]
            if found:
                rows += found
                hits.append(path)
        return rows, hits

    def import_filings(self, cik: int) -> dict[str, JsonValue]:
        """Replace the CIK's filings. Finding none clears the old copy rather than keeping it."""
        rows, hits = self._collect("filings", cik, FILING_COLUMNS)
        if rows:
            self.store.replace_rows("filings", cik, rows, scope={"all": True}, parts=hits)
        else:
            self.store.clear_import("filings", cik)
        return {"filings": len(rows), "filings_parts": list[JsonValue](hits)}

    def import_facts(self, cik: int, tags: Sequence[str] = ()) -> dict[str, JsonValue]:
        """Replace the CIK's facts, recording the tag filter so a narrow copy is never full."""
        arrow = _arrow()

        def by_tag(parquet: ParquetFileLike) -> ArrowArray:
            return arrow.pc.is_in(
                parquet.read(["tag"]).column(0), value_set=arrow.pa.array(list(tags))
            )

        rows, hits = self._collect("facts", cik, FACT_COLUMNS, by_tag if tags else None)
        if rows:
            scope: dict[str, JsonValue] = {"tags": list[JsonValue](tags) if tags else None}
            self.store.replace_rows("facts", cik, rows, scope=scope, parts=hits)
        else:
            self.store.clear_import("facts", cik)
        return {"facts": len(rows), "facts_parts": list[JsonValue](hits)}


def _batches(items: list[PartInfo], size: int) -> Iterable[list[PartInfo]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


# ------------------------------------------------------------------------ CLI


def _run_import(
    args: argparse.Namespace, store: FilingsStore, reader: SnapshotReader
) -> dict[str, JsonValue]:
    importer = FilingsImporter(store, reader)
    ciks = [normalize_cik(value) for value in args.cik]
    results: list[JsonValue] = []
    problems: list[JsonValue] = []
    if args.command == "issuers":
        summary = importer.import_issuers(ciks=ciks, names=args.name)
        if not summary["issuers"]:
            problems.append("no issuer matched the given CIKs or names")
        results.append(summary)
    else:
        tables = set(args.tables)
        if "issuers" in tables:
            summary = importer.import_issuers(ciks=ciks)
            found = summary["found_ciks"]
            seen = {c for c in found if isinstance(c, int)} if isinstance(found, list) else set()
            for cik in sorted(set(ciks) - seen):
                problems.append(f"CIK {cik}: no issuer row in the snapshot")
        for cik in ciks:
            entry: dict[str, JsonValue] = {"cik": padded(cik)}
            if "filings" in tables:
                entry |= importer.import_filings(cik)
                if not entry["filings"]:
                    problems.append(f"CIK {cik}: no filings in the snapshot")
            if "facts" in tables:
                entry |= importer.import_facts(cik, args.tag)
                if not entry["facts"]:
                    problems.append(f"CIK {cik}: no XBRL facts in the snapshot")
            results.append(entry)
    return {
        "store": str(args.store / STORE_FILE),
        "snapshot": cast(JsonValue, importer.snapshot.model_dump()),
        "results": results,
        "problems": problems,
        "transfer": {"requests": reader.requests, "bytes": reader.bytes},
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pergamon-filings",
        description="Copy SEC filing data for chosen CIKs from the public syncster-data "
        "Hugging Face dataset into a local store. Never contacts SEC.gov.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot", help="Show the dataset revision and terms; writes nothing.")
    show = sub.add_parser("show", help="Summarise a store.")
    show.add_argument("--store", type=Path, required=True)
    for name, text in (("import", "Import issuer, filings and facts."), ("issuers", "Issuers.")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--store", type=Path, required=True)
        cmd.add_argument("--cik", action="append", default=[], help="CIK, repeatable.")
        cmd.add_argument("--max-mb", type=int, default=DEFAULT_MAX_BYTES // 1024 // 1024)
        if name == "issuers":
            cmd.add_argument("--name", action="append", default=[], help="Name substring.")
        else:
            cmd.add_argument("--tag", action="append", default=[], help="Limit facts to a tag.")
            cmd.add_argument(
                "--tables",
                nargs="+",
                choices=("issuers", "filings", "facts"),
                default=["issuers", "filings", "facts"],
            )
    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            with httpx.Client(timeout=60.0) as client:
                snapshot = SnapshotReader(client).snapshot()
                payload: JsonValue = cast(JsonValue, snapshot.model_dump())
        elif args.command == "show":
            with closing(FilingsStore(args.store / STORE_FILE, create=False)) as store:
                payload = store.summary()
        else:
            if args.command == "import" and not args.cik:
                parser.error("import needs at least one --cik")
            if args.command == "issuers" and not (args.cik or args.name):
                parser.error("issuers needs --cik or --name")
            with (
                closing(FilingsStore(args.store / STORE_FILE, create=True)) as store,
                httpx.Client(timeout=60.0) as client,
            ):
                reader = SnapshotReader(client, max_bytes=args.max_mb * 1024 * 1024)
                payload = _run_import(args, store, reader)
    except (PergamonError, ValueError) as exc:
        print(f"error: {getattr(exc, 'message', exc)}", file=sys.stderr)
        return 1
    print(json.dumps(payload, indent=2, default=str))
    problems = payload.get("problems") if isinstance(payload, dict) else None
    return 2 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
