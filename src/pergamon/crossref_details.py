"""Typed Crossref update notices and cited references, parsed from works records.

Crossref records an update (correction, retraction, expression of concern, ...) on both
sides of the relation: the notice carries ``update-to`` and the changed work carries
``updated-by``. Neither field is guaranteed to be deposited, so an empty result here
means "no update metadata was returned", never "the work is clean".
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.primitive_utils import as_dict, as_list

UpdateDirection = Literal["updated-by", "update-to"]

DOI_PATTERN = r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:)?10\.\d{4,9}/\S+$"
_DOI_PREFIX = re.compile(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:)")

ABSENCE_CAVEAT = (
    "Crossref returns update metadata only when a publisher or Retraction Watch supplied it. "
    "An empty list does not show that the work was never corrected or retracted; check the "
    "publisher page before treating it as unchanged."
)


def work_date(
    record: Mapping[str, JsonValue]
) -> tuple[datetime | None, str | None, str | None]:
    """Return the publication timestamp, the date at its original precision, and its source."""
    for key in ("published", "issued", "created"):
        container = as_dict(record.get(key))
        if container is None:
            continue
        parts = as_list(container.get("date-parts"))
        if not parts:
            continue
        first = as_list(parts[0])
        if not first:
            continue
        if any(type(part) is not int for part in first[:3]):
            continue
        values = [part for part in first[:3] if isinstance(part, int)]
        if values:
            year = values[0]
            month = values[1] if len(values) > 1 else 1
            day = values[2] if len(values) > 2 else 1
            try:
                value = datetime(year, month, day, tzinfo=UTC)
            except ValueError:
                return None, None, None
            length = (4, 7, 10)[len(values) - 1]
            return value, value.date().isoformat()[:length], key
    return None, None, None


def normalize_doi(value: str) -> str:
    """Strip resolver prefixes and surrounding space; Crossref compares DOIs case-insensitively."""
    return _DOI_PREFIX.sub("", value.strip())


class UpdateNotice(BaseModel):
    """One side of a Crossref update relation, with the deposit that asserted it."""

    direction: UpdateDirection
    related_doi: str
    type: str | None = None
    label: str | None = None
    source: str | None = None
    updated: str | None = None
    record_id: str | None = None
    title: str | None = None
    found_in: list[str] = Field(default_factory=list)


class CitedReference(BaseModel):
    """A reference as the citing publisher deposited it; most fields are often absent."""

    key: str | None = None
    doi: str | None = None
    doi_asserted_by: str | None = None
    article_title: str | None = None
    journal_title: str | None = None
    volume_title: str | None = None
    series_title: str | None = None
    author: str | None = None
    year: str | None = None
    volume: str | None = None
    issue: str | None = None
    first_page: str | None = None
    unstructured: str | None = None


def _text(value: JsonValue | None) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _first_title(value: JsonValue | None) -> str | None:
    if isinstance(value, list):
        return next((t for t in (_text(item) for item in value) if t), None)
    return _text(value)


def _updated_text(value: JsonValue | None) -> str | None:
    if not isinstance(value, dict):
        return None
    stamp = _text(value.get("date-time"))
    if stamp:
        return stamp
    parts = value.get("date-parts")
    if isinstance(parts, list) and parts and isinstance(parts[0], list):
        numbers = [p for p in parts[0][:3] if isinstance(p, int) and not isinstance(p, bool)]
        if numbers:
            return "-".join(f"{n:04d}" if i == 0 else f"{n:02d}" for i, n in enumerate(numbers))
    return None


def parse_update_entries(
    value: JsonValue | None, direction: UpdateDirection, *, found_in: str
) -> list[UpdateNotice]:
    """Read an ``updated-by`` or ``update-to`` array; malformed entries are skipped."""
    if not isinstance(value, list):
        return []
    notices: list[UpdateNotice] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        doi = _text(entry.get("DOI"))
        if not doi:
            continue
        notices.append(
            UpdateNotice(
                direction=direction,
                related_doi=doi,
                type=_text(entry.get("type")),
                label=_text(entry.get("label")),
                source=_text(entry.get("source")),
                updated=_updated_text(entry.get("updated")),
                record_id=_text(entry.get("record-id")),
                found_in=[found_in],
            )
        )
    return notices


def notices_from_filter_items(items: list[JsonValue], target_doi: str) -> list[UpdateNotice]:
    """Notices listed by ``filter=updates:<doi>``, read from their own ``update-to`` entry."""
    wanted = target_doi.lower()
    notices: list[UpdateNotice] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        notice_doi = _text(item.get("DOI"))
        if not notice_doi:
            continue
        title = _first_title(item.get("title"))
        matched = [
            n
            for n in parse_update_entries(
                item.get("update-to"), "update-to", found_in="filter:updates"
            )
            if n.related_doi.lower() == wanted
        ]
        for entry in matched:
            notices.append(
                entry.model_copy(
                    update={"direction": "updated-by", "related_doi": notice_doi, "title": title}
                )
            )
    return notices


def merge_notices(*groups: list[UpdateNotice]) -> list[UpdateNotice]:
    """Combine the same relation seen through two routes, keeping every route that saw it."""
    merged: dict[tuple[str, str, str | None], UpdateNotice] = {}
    for group in groups:
        for notice in group:
            key = (notice.direction, notice.related_doi.lower(), notice.type)
            existing = merged.get(key)
            if existing is None:
                merged[key] = notice.model_copy(deep=True)
                continue
            for route in notice.found_in:
                if route not in existing.found_in:
                    existing.found_in.append(route)
            for field in ("label", "source", "updated", "record_id", "title"):
                if getattr(existing, field) is None and getattr(notice, field) is not None:
                    setattr(existing, field, getattr(notice, field))
    return list(merged.values())


def parse_references(work: dict[str, JsonValue]) -> list[CitedReference] | None:
    """Deposited references, or None when the publisher did not expose a reference list."""
    raw = work.get("reference")
    if not isinstance(raw, list):
        return None
    references: list[CitedReference] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        references.append(
            CitedReference(
                key=_text(entry.get("key")),
                doi=_text(entry.get("DOI")),
                doi_asserted_by=_text(entry.get("doi-asserted-by")),
                article_title=_text(entry.get("article-title")),
                journal_title=_text(entry.get("journal-title")),
                volume_title=_text(entry.get("volume-title")),
                series_title=_text(entry.get("series-title")),
                author=_text(entry.get("author")),
                year=_text(entry.get("year")),
                volume=_text(entry.get("volume")),
                issue=_text(entry.get("issue")),
                first_page=_text(entry.get("first-page")),
                unstructured=_text(entry.get("unstructured")),
            )
        )
    return references


def work_title(work: dict[str, JsonValue]) -> str | None:
    return _first_title(work.get("title"))
