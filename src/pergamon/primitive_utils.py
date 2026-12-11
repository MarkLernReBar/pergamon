from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TypeVar

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitives import Entity, Primitive

PrimitiveMapper = Callable[
    [str, str, JsonValue, Mapping[str, JsonValue]],
    list[Primitive],
]

_RECORD_KEYS = (
    "items",
    "records",
    "results",
    "hits",
    "entries",
    "jobs",
    "postings",
    "studies",
    "packages",
    "products",
    "molecules",
    "properties",
    "observations",
    "predictions",
    "entities",
    "pages",
    "summaries",
    "awards",
    "documents",
    "agencies",
    "breweries",
    "places",
    "data",
)

_IDENTIFIER_KEYS = {
    "doi": "doi",
    "DOI": "doi",
    "pmid": "pmid",
    "PMCID": "pmcid",
    "cik": "cik",
    "CIK": "cik",
    "lei": "lei",
    "npi": "npi",
    "accession": "accession",
    "CID": "pubchem_cid",
    "code": "code",
    "number": "number",
    "id": "source_id",
    "ID": "source_id",
    "uid": "source_id",
    "key": "source_key",
    "shortcode": "shortcode",
    "objectID": "object_id",
    "node_id": "node_id",
    "uuid": "uuid",
}

_TITLE_KEYS = (
    "title",
    "name",
    "product_name",
    "scientificName",
    "legalName",
    "text",
    "headline",
    "display_name",
    "full_name",
    "pref_name",
    "organization_name",
    "recipient_name",
    "award_id",
    "question",
)

_URL_KEYS = (
    "url",
    "link",
    "html_url",
    "fullurl",
    "jobUrl",
    "hostedUrl",
    "absolute_url",
    "guid",
    "uri",
    "website",
)

_SUMMARY_KEYS = ("summary", "abstract", "description", "excerpt", "notes")

T = TypeVar("T")


def as_dict(value: JsonValue | None) -> dict[str, JsonValue] | None:
    if isinstance(value, dict):
        return value
    return None


def as_list(value: JsonValue | None) -> list[JsonValue] | None:
    if isinstance(value, list):
        return value
    return None


def get_path(value: JsonValue | None, path: str) -> JsonValue | None:
    if not path or path == "$":
        return value
    current: JsonValue | None = value
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None
    return current


def first_value(record: Mapping[str, JsonValue], keys: tuple[str, ...]) -> JsonValue | None:
    for key in keys:
        value = record.get(key)
        if value is not None and value != "":
            return value
    return None


def string_value(value: JsonValue | None) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def text_value(value: JsonValue | None) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def number_value(value: JsonValue | None) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def int_value(value: JsonValue | None) -> int | None:
    number = number_value(value)
    return int(number) if number is not None else None


def parse_datetime(value: JsonValue | None) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 1900 <= int(value) <= 2200:
            return datetime(int(value), 1, 1, tzinfo=UTC)
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        if len(text) == 4 and text.isdigit():
            return datetime(int(text), 1, 1, tzinfo=UTC)
        if len(text) == 10:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def strip_html(value: JsonValue | None) -> str | None:
    text = text_value(value)
    if text is None:
        return None
    without_tags = re.sub(r"<[^>]+>", " ", text)
    return " ".join(without_tags.split()) or None


def primitive_id(provider: str, *parts: object) -> str:
    cleaned = [str(part).strip() for part in parts if part is not None and str(part).strip()]
    if not cleaned:
        cleaned = ["unknown"]
    return ":".join([provider, *cleaned])


def stable_id(provider: str, value: JsonValue) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(payload.encode()).hexdigest()[:20]
    return f"{provider}:{digest}"


def identifiers_from(record: Mapping[str, JsonValue], *extra_keys: str) -> dict[str, str]:
    identifiers: dict[str, str] = {}
    for source_key, target_key in _IDENTIFIER_KEYS.items():
        value = string_value(record.get(source_key))
        if value:
            identifiers.setdefault(target_key, value)
    for key in extra_keys:
        value = string_value(record.get(key))
        if value:
            identifiers.setdefault(key, value)
    return identifiers


def first_string(record: Mapping[str, JsonValue], *keys: str) -> str | None:
    for key in keys:
        value = text_value(record.get(key))
        if value:
            return value
    return None


def _generic_records(data: JsonValue) -> list[JsonValue]:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in _RECORD_KEYS:
        value = data.get(key)
        if isinstance(value, list):
            return value
    return [data]


def generic_primitives(
    provider: str,
    capability: str,
    data: JsonValue,
) -> list[Primitive]:
    primitives: list[Primitive] = []
    for index, record_value in enumerate(_generic_records(data)):
        record = as_dict(record_value)
        if record is None:
            continue
        title = first_string(record, *_TITLE_KEYS) or f"{provider} {capability} record {index + 1}"
        url = first_string(record, *_URL_KEYS)
        identifiers = identifiers_from(record)
        source_id = (
            identifiers.get("source_id")
            or identifiers.get("doi")
            or identifiers.get("source_key")
            or identifiers.get("code")
            or identifiers.get("number")
        )
        labels: list[str] = []
        for key in ("type", "category", "kind", "status"):
            value = string_value(record.get(key))
            if value:
                labels.append(value)
        for key in ("tags", "categories"):
            values = as_list(record.get(key))
            if values:
                labels.extend(item for item in (string_value(entry) for entry in values) if item)
        primitives.append(
            Entity(
                id=primitive_id(provider, source_id or stable_id(provider, record)),
                provider=provider,
                title=title,
                name=title,
                entity_type=f"{provider}.{capability}",
                summary=first_string(record, *_SUMMARY_KEYS),
                url=url,
                identifiers=identifiers,
                labels=list(dict.fromkeys(labels)),
                published_at=parse_datetime(
                    first_value(
                        record,
                        ("published_at", "published", "date", "created", "updated", "year"),
                    )
                ),
                attributes=dict(record),
            )
        )
    return primitives


class PrimitiveMapperRegistry:
    def __init__(self) -> None:
        self._mappers: dict[tuple[str, str], PrimitiveMapper] = {}

    def register(
        self,
        provider: str,
        capability: str,
        mapper: PrimitiveMapper,
    ) -> None:
        self._mappers[(provider, capability)] = mapper

    def mapper(
        self,
        provider: str,
        capability: str,
    ) -> Callable[[PrimitiveMapper], PrimitiveMapper]:
        def decorator(mapper: PrimitiveMapper) -> PrimitiveMapper:
            self.register(provider, capability, mapper)
            return mapper

        return decorator

    def has_mapper(self, provider: str, capability: str) -> bool:
        return (provider, capability) in self._mappers

    def map(
        self,
        provider: str,
        capability: str,
        data: JsonValue,
        options: Mapping[str, JsonValue],
    ) -> list[Primitive]:
        mapper = self._mappers.get((provider, capability))
        if mapper is None:
            return generic_primitives(provider, capability, data)
        try:
            return mapper(provider, capability, data, options)
        except PrimitiveMappingError:
            raise
        except Exception as exc:
            raise PrimitiveMappingError(
                f"Failed to map primitives for {provider}/{capability}",
                details={"error": type(exc).__name__},
            ) from exc

    def coverage(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for provider, capability in sorted(self._mappers):
            result.setdefault(provider, []).append(capability)
        return result
