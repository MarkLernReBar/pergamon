"""Reproducible research tables, field lineage and conservative snapshot comparison."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Iterable
from typing import TypeVar
from urllib.parse import urlsplit

from pydantic import JsonValue

from pergamon.errors import InvalidOptions
from pergamon.questions import AskRequest, Changes, CitedTable, Fact, Report, Row, Snapshot
from pergamon.research import Record, SourceResult


def _linkable(url: str | None) -> bool:
    """Keep legacy links in the evidence record without making them table citations."""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and "." in parsed.hostname
            and parsed.username is None
            and parsed.password is None
        )
    except ValueError:
        return False


def record_row(index: int, record: Record) -> Row:
    fields: dict[str, Fact] = {}
    data = record.model_dump(mode="json", exclude_none=True)
    for key in ("id", "title", "url", "kind", "identifiers"):
        if key == "url" and not _linkable(record.url):
            continue
        if key in data and data[key] != {}:
            fields[key] = Fact(value=data[key], source=index, record_id=record.id, path=key)
    for name, value in record.facts.items():
        if value is not None:
            key = name if name not in fields else "facts." + name
            fields[key] = Fact(value=value, source=index, record_id=record.id, path="facts." + name)
    return Row(key=record.id, fields=fields)


def digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def query_digest(request: AskRequest) -> str:
    return digest(request.model_dump(mode="json", exclude={"previous", "preview", "fresh"}))


def check_previous(request: AskRequest) -> None:
    if request.previous and request.previous.query_hash != query_digest(request):
        raise InvalidOptions("Refresh requires the original question and result limits.")


def _fingerprint(row: Row) -> str:
    def stable(cell: Fact) -> object:
        return cell.record_id, cell.path, cell.value, cell.confidence

    return digest(
        {
            "fields": {name: stable(v) for name, v in row.fields.items()},
            "gaps": row.gaps,
            "links": {k: v.model_dump() for k, v in row.links.items()},
            "conflicts": {
                name: [stable(v) for v in items] for name, items in row.conflicts.items()
            },
        }
    )


def row_fingerprints(report: CitedTable) -> dict[str, str]:
    return {row.key: _fingerprint(row) for row in report.rows}


def difference(before: Snapshot, after: Snapshot) -> Changes:
    if before.query_hash != after.query_hash:
        raise InvalidOptions("Cannot compare snapshots of different research questions.")
    return compare_entries(before.entries, after.entries, exhaustive=after.exhaustive)


def compare_entries(old: dict[str, str], new: dict[str, str], *, exhaustive: bool) -> Changes:
    """Compare stable identities, including across multiple bounded snapshots."""
    shared = new.keys() & old.keys()
    changed = sorted(key for key in shared if old[key] != new[key])
    missing = sorted(old.keys() - new.keys())
    return Changes(
        added=sorted(new.keys() - old.keys()),
        changed=changed,
        removed=missing if exhaustive else [],
        unobserved=[] if exhaustive else missing,
        unchanged=len(shared) - len(changed),
    )


_Table = TypeVar("_Table", bound=CitedTable)


def finish(report: Report, request: AskRequest) -> Report:
    return finish_table(report, query_digest(request), request.previous)


def finish_table(report: _Table, query_hash: str, previous: Snapshot | None) -> _Table:
    if report.status in ("complete", "partial", "empty", "failed"):
        current = Snapshot(
            query_hash=query_hash,
            entries=row_fingerprints(report),
            exhaustive=report.coverage.exhaustive and report.status in ("complete", "empty"),
        )
        if previous:
            report.changes = difference(previous, current)
        # A failed read never replaces a known-good baseline.
        if report.status != "failed":
            report.snapshot = current
    return type(report).model_validate(report.model_dump())


def _csv_text(value: JsonValue) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _citation(source: SourceResult, cell: Fact) -> dict[str, JsonValue]:
    p = source.provenance
    if p is None:
        raise ValueError("A published fact must have a source")
    return {
        "provider": source.call.provider,
        "capability": source.call.capability,
        "record_id": cell.record_id,
        "path": cell.path,
        "confidence": cell.confidence,
        "source_urls": list[JsonValue](p.source_urls),
        "fetched_at": p.fetched_at.isoformat(),
        "attribution": p.attribution,
        "license": p.license,
    }


def csv_lines(report: CitedTable) -> Iterable[str]:
    """Emit a stable union of columns. Preserve qualifications and source links per row."""
    if not report.rows:
        raise InvalidOptions("No research rows to export. Inspect the JSON result for details.")
    columns = sorted({k for row in report.rows for k in row.fields})
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)

    def line(cells: Iterable[str]) -> str:
        stream.seek(0)
        stream.truncate(0)
        writer.writerow(cells)
        return stream.getvalue()

    yield line(
        [
            "row_key",
            *[_csv_text(c) for c in columns],
            "research_status",
            "scope",
            "limitations",
            "missing_evidence",
            "conflicting_evidence",
            "identity_links",
            "field_sources",
        ]
    )
    for row in report.rows:
        refs = {name: _citation(report.sources[f.source], f) for name, f in row.fields.items()}
        conflicts = {
            key: [{"value": f.value, **_citation(report.sources[f.source], f)} for f in cells]
            for key, cells in row.conflicts.items()
        }
        yield line(
            [
                _csv_text(row.key),
                *[_csv_text(row.fields[c].value) if c in row.fields else "" for c in columns],
                report.status,
                _csv_text(report.coverage.scope),
                json.dumps(report.coverage.limitations, ensure_ascii=False),
                json.dumps(row.gaps, ensure_ascii=False),
                json.dumps(conflicts, ensure_ascii=False),
                json.dumps(
                    {k: link.model_dump() for k, link in row.links.items()}, ensure_ascii=False
                ),
                json.dumps(refs, ensure_ascii=False, separators=(",", ":")),
            ]
        )


def plain_lines(report: CitedTable) -> Iterable[str]:
    """Emit values with one source link per row, for a spreadsheet or a chat client.

    ``csv_lines`` cites every field, so its size grows with rows times fields. This keeps
    the row key, which reopens the full citation from the same session.
    """
    if not report.rows:
        raise InvalidOptions("No research rows to export. Inspect the JSON result for details.")
    columns = list(dict.fromkeys(name for row in report.rows for name in row.fields))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        ["row_key", *[_csv_text(c) for c in columns], "research_status", "source_url", "read_at"]
    )
    for row in report.rows:
        first = next(iter(row.fields.values()), None)
        origin = report.sources[first.source].provenance if first else None
        writer.writerow(
            [
                _csv_text(row.key),
                *[_csv_text(row.fields[c].value) if c in row.fields else "" for c in columns],
                report.status,
                _csv_text(origin.source_urls[0]) if origin and origin.source_urls else "",
                origin.fetched_at.isoformat() if origin else "",
            ]
        )
        yield stream.getvalue()
        stream.seek(0)
        stream.truncate(0)
