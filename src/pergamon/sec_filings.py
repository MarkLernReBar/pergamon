"""Parsing and URL helpers for the SEC EDGAR company submissions feed.

The submissions endpoint returns a `filings.recent` block as parallel arrays.
This module turns those arrays into one dict per filing, adds the exact archive
URL of the primary document, and sorts newest first so offset paging is stable.
Only the recent block is modelled; older filings live in the paged
`filings.files` files and are reported, not fetched.
"""

from __future__ import annotations

from urllib.parse import quote

from pydantic import JsonValue

from pergamon.errors import UpstreamError
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    parse_datetime,
    primitive_id,
    string_value,
)
from pergamon.primitives import Filing, Link

SEC_ARCHIVES_ROOT = "https://www.sec.gov/Archives/edgar/data"

# (row key, upstream column in filings.recent)
_RECENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("accession_number", "accessionNumber"),
    ("form_type", "form"),
    ("filed_at", "filingDate"),
    ("period_end", "reportDate"),
    ("accepted_at", "acceptanceDateTime"),
    ("primary_document", "primaryDocument"),
    ("primary_document_description", "primaryDocDescription"),
    ("file_number", "fileNumber"),
    ("film_number", "filmNumber"),
    ("items", "items"),
    ("size", "size"),
    ("is_xbrl", "isXBRL"),
    ("is_inline_xbrl", "isInlineXBRL"),
)

_MEDIA_TYPES: dict[str, str] = {
    ".htm": "text/html",
    ".html": "text/html",
    ".txt": "text/plain",
    ".xml": "application/xml",
    ".xbrl": "application/xml",
    ".pdf": "application/pdf",
    ".json": "application/json",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
}


def _cik_path_segment(cik: str) -> str | None:
    digits = "".join(char for char in cik if char.isdigit())
    if not digits:
        return None
    return str(int(digits))


def _accession_path_segment(accession_number: str) -> str | None:
    segment = accession_number.replace("-", "").strip()
    return segment if segment.isdigit() else None


def filing_index_url(cik: str, accession_number: str) -> str | None:
    """Return the SEC archive directory for a filing, or None when it cannot exist."""
    cik_segment = _cik_path_segment(cik)
    accession_segment = _accession_path_segment(accession_number)
    if cik_segment is None or accession_segment is None:
        return None
    return f"{SEC_ARCHIVES_ROOT}/{cik_segment}/{accession_segment}/"


def filing_document_url(
    cik: str, accession_number: str, primary_document: str | None
) -> str | None:
    """Return the exact archive URL of the filing's primary document.

    SEC serves documents from a path built from the CIK, the accession number
    without separators, and the upstream `primaryDocument` value, which may
    itself contain subdirectories (inline-XBRL viewer documents do).
    """
    base = filing_index_url(cik, accession_number)
    document = (primary_document or "").strip().lstrip("/")
    if base is None or not document:
        return None
    parts = document.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return f"{base}{quote(document, safe='/')}"


def document_media_type(url: str) -> str | None:
    _, _, last = url.rpartition("/")
    name, dot, extension = last.rpartition(".")
    if not dot or not name or not extension:
        return None
    return _MEDIA_TYPES.get(f".{extension.lower()}")


def older_submission_files(payload: dict[str, JsonValue]) -> list[JsonValue] | None:
    """Return the upstream list of paged older-filing files, or None when it is missing."""
    filings = as_dict(payload.get("filings")) or {}
    return as_list(filings.get("files"))


def older_filing_count(payload: dict[str, JsonValue]) -> int | None:
    """Older filings SEC counts, or None when the feed does not say."""
    files = older_submission_files(payload)
    if files is None:
        return None
    counts = [int_value((as_dict(entry) or {}).get("filingCount")) for entry in files]
    known = [count for count in counts if count is not None]
    return sum(known) if len(known) == len(counts) else None


def older_filings_available(payload: dict[str, JsonValue]) -> bool | None:
    """Whether SEC lists older files, or None when the feed does not say."""
    files = older_submission_files(payload)
    return None if files is None else bool(files)


def _column_value(recent: dict[str, JsonValue], column: str, index: int) -> JsonValue | None:
    values = as_list(recent.get(column))
    if values is None or index >= len(values):
        return None
    return values[index]


def _text(value: JsonValue | None) -> str | None:
    text = string_value(value)
    if text is None:
        return None
    stripped = text.strip()
    return stripped or None


def _flag(value: JsonValue | None) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "y", "yes"}
    return False


def _sort_key(row: dict[str, JsonValue]) -> tuple[str, str, str]:
    def part(key: str) -> str:
        value = row.get(key)
        return value if isinstance(value, str) else ""

    return (part("filed_at"), part("accepted_at"), part("accession_number"))


def recent_filing_rows(
    payload: dict[str, JsonValue], *, cik: str, entity_name: str | None = None
) -> tuple[list[dict[str, JsonValue]], int]:
    """Build one row per recent filing, newest first, and count the ones skipped.

    Rows without an accession number are skipped: they have no stable identity
    and no archive URL. Missing or short columns are tolerated; a filing with a
    missing form or date is still returned with that field absent. A feed without
    the accession number column is unreadable, not empty.
    """
    filings = as_dict(payload.get("filings")) or {}
    recent = as_dict(filings.get("recent")) or {}
    resolved_name = entity_name or _text(payload.get("name")) or "SEC registrant"
    accessions = as_list(recent.get("accessionNumber"))
    if accessions is None:
        raise UpstreamError(
            "SEC submissions have no accessionNumber column. The answer could not be read, so it "
            "is not evidence that nothing was filed"
        )
    rows: list[dict[str, JsonValue]] = []
    for index, accession_value in enumerate(accessions):
        accession_number = _text(accession_value)
        if accession_number is None:
            continue
        row: dict[str, JsonValue] = {
            "cik": cik,
            "entity_name": resolved_name,
            "accession_number": accession_number,
        }
        for key, column in _RECENT_COLUMNS:
            if key == "accession_number":
                continue
            value = _column_value(recent, column, index)
            if key == "size":
                row[key] = int_value(value)
            elif key in ("is_xbrl", "is_inline_xbrl"):
                row[key] = _flag(value)
            else:
                row[key] = _text(value)
        primary_document = _text(row.get("primary_document"))
        row["primary_document_url"] = filing_document_url(cik, accession_number, primary_document)
        row["filing_index_url"] = filing_index_url(cik, accession_number)
        rows.append(row)
    if accessions and not rows:
        raise UpstreamError(
            "SEC filings could not be read, so this is not evidence that nothing was filed"
        )
    rows.sort(key=_sort_key, reverse=True)
    return rows, len(accessions) - len(rows)


def filing_primitive(
    provider: str, record: dict[str, JsonValue], *, tickers: list[str] | None = None
) -> Filing:
    """Map one row from `recent_filing_rows` to the typed Filing primitive."""
    accession_number = _text(record.get("accession_number"))
    cik = _text(record.get("cik")) or ""
    entity_name = _text(record.get("entity_name")) or "SEC registrant"
    form_type = _text(record.get("form_type"))
    primary_document = _text(record.get("primary_document"))
    primary_url = _text(record.get("primary_document_url")) or filing_document_url(
        cik, accession_number or "", primary_document
    )
    index_url = _text(record.get("filing_index_url")) or filing_index_url(
        cik, accession_number or ""
    )
    documents: list[Link] = []
    if primary_url:
        documents.append(
            Link(
                url=primary_url,
                rel="primary_document",
                media_type=document_media_type(primary_url),
            )
        )
    if index_url:
        documents.append(Link(url=index_url, rel="filing_index", media_type="text/html"))
    identifiers: dict[str, str] = {}
    if cik:
        identifiers["cik"] = cik
    if accession_number:
        identifiers["accession_number"] = accession_number
    if tickers:
        identifiers["ticker"] = tickers[0]
    summary_parts = [form_type or "Filing"]
    filed_at = _text(record.get("filed_at"))
    if filed_at:
        summary_parts.append(f"filed {filed_at}")
    summary_parts.append(f"for {entity_name}")
    period_end = _text(record.get("period_end"))
    if period_end:
        summary_parts.append(f"period {period_end}")
    title = f"{entity_name} {form_type}" if form_type else f"{entity_name} filing"
    return Filing(
        id=primitive_id(provider, cik, accession_number or primary_url or entity_name),
        provider=provider,
        title=title.strip(),
        summary=", ".join(summary_parts),
        url=primary_url,
        identifiers=identifiers,
        labels=[form_type] if form_type else [],
        published_at=parse_datetime(filed_at),
        entity_name=entity_name,
        form_type=form_type,
        filed_at=parse_datetime(filed_at),
        period_end=parse_datetime(period_end),
        accession_number=accession_number,
        documents=documents,
        attributes=dict(record),
    )
