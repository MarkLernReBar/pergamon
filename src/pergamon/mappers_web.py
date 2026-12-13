from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
    strip_html,
)
from pergamon.primitives import Discussion, Document, Entity, Person, Primitive


def _require_dict(value: JsonValue | None, context: str) -> dict[str, JsonValue]:
    result = as_dict(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected object for {context}")
    return result


def _require_list(value: JsonValue | None, context: str) -> list[JsonValue]:
    result = as_list(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected array for {context}")
    return result


def _discussion(provider: str, record: dict[str, JsonValue]) -> Discussion:
    item_id = string_value(record.get("id")) or string_value(record.get("objectID"))
    title = (
        string_value(record.get("title"))
        or string_value(record.get("story_title"))
        or strip_html(record.get("text"))
        or f"Hacker News item {item_id or ''}"
    )
    author = string_value(record.get("by")) or string_value(record.get("author"))
    url = (
        string_value(record.get("url"))
        or string_value(record.get("story_url"))
        or (f"https://news.ycombinator.com/item?id={item_id}" if item_id else None)
    )
    score_value = record.get("score")
    descendants_value = record.get("descendants")
    comments_value = record.get("num_comments")
    score = score_value if isinstance(score_value, int) else None
    if isinstance(descendants_value, int):
        comment_count = descendants_value
    elif isinstance(comments_value, int):
        comment_count = comments_value
    else:
        comment_count = None
    return Discussion(
        id=primitive_id(provider, item_id or url or title),
        provider=provider,
        title=title[:300],
        summary=strip_html(record.get("text")),
        url=url,
        author=author,
        score=score,
        comment_count=comment_count,
        published_at=parse_datetime(record.get("time") or record.get("created_at")),
        labels=[value for value in (string_value(record.get("type")),) if value],
        attributes=dict(record),
    )


def hackernews_items(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Hacker News data")
    if capability == "feed.list":
        items = _require_list(payload.get("items"), "Hacker News items")
        return [_discussion(provider, _require_dict(item, "HN item")) for item in items]
    if capability == "items.get":
        return [_discussion(provider, _require_dict(payload.get("item"), "HN item"))]
    hits = _require_list(payload.get("hits"), "Hacker News hits")
    return [_discussion(provider, _require_dict(item, "HN hit")) for item in hits]


def hackernews_user(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Hacker News user")
    user = _require_dict(payload.get("user"), "Hacker News user")
    username = string_value(user.get("id")) or "user"
    return [
        Person(
            id=primitive_id(provider, username),
            provider=provider,
            title=username,
            name=username,
            summary=strip_html(user.get("about")),
            url=f"https://news.ycombinator.com/user?id={username}",
            identifiers={"hn_username": username},
            attributes=dict(user),
        )
    ]


def _wordpress_document(
    provider: str, record: dict[str, JsonValue], document_type: str
) -> Document:
    post_id = string_value(record.get("id"))
    title_record = as_dict(record.get("title")) or {}
    title = (
        string_value(title_record.get("rendered"))
        or string_value(record.get("title"))
        or "Untitled"
    )
    excerpt_record = as_dict(record.get("excerpt")) or {}
    content_record = as_dict(record.get("content")) or {}
    return Document(
        id=primitive_id(provider, post_id or title),
        provider=provider,
        title=title,
        summary=strip_html(excerpt_record.get("rendered")),
        url=string_value(record.get("link")),
        identifiers={"wordpress_id": post_id} if post_id else {},
        document_type=document_type,
        published_at=parse_datetime(record.get("date")),
        updated_at=parse_datetime(record.get("modified")),
        content=strip_html(content_record.get("rendered")),
        attributes=dict(record),
    )


def wordpress_posts(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "WordPress data")
    if capability == "posts.get":
        return [
            _wordpress_document(
                provider, _require_dict(payload.get("post"), "WordPress post"), "wordpress_post"
            )
        ]
    if capability == "pages.get":
        return [
            _wordpress_document(
                provider, _require_dict(payload.get("page"), "WordPress page"), "wordpress_page"
            )
        ]
    if capability == "pages.search":
        pages = _require_list(payload.get("pages"), "WordPress pages")
        return [
            _wordpress_document(provider, _require_dict(item, "WordPress page"), "wordpress_page")
            for item in pages
        ]
    posts = _require_list(payload.get("posts"), "WordPress posts")
    return [
        _wordpress_document(provider, _require_dict(item, "WordPress post"), "wordpress_post")
        for item in posts
    ]


def wordpress_terms(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "WordPress terms")
    terms = _require_list(payload.get("terms"), "WordPress terms")
    taxonomy = string_value(payload.get("taxonomy")) or "term"
    primitives: list[Primitive] = []
    for item in terms:
        term = _require_dict(item, "WordPress term")
        name = string_value(term.get("name")) or "Term"
        term_id = string_value(term.get("id"))
        primitives.append(
            Entity(
                id=primitive_id(provider, taxonomy, term_id or name),
                provider=provider,
                title=name,
                name=name,
                entity_type=f"wordpress_{taxonomy}",
                url=string_value(term.get("link")),
                identifiers={"wordpress_id": term_id} if term_id else {},
                attributes=dict(term),
            )
        )
    return primitives


def _wikipedia_document(provider: str, record: dict[str, JsonValue]) -> Document:
    page_id = string_value(record.get("pageid"))
    title = string_value(record.get("title")) or "Wikipedia page"
    return Document(
        id=primitive_id(provider, page_id or title),
        provider=provider,
        title=title,
        summary=string_value(record.get("extract")),
        url=string_value(record.get("fullurl")),
        identifiers={"wikipedia_page_id": page_id} if page_id else {},
        document_type="wikipedia_article",
        content=string_value(record.get("extract")),
        attributes=dict(record),
    )


def wikipedia_pages(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Wikipedia data")
    if capability == "pages.get":
        return [_wikipedia_document(provider, _require_dict(payload.get("page"), "Wikipedia page"))]
    pages = _require_list(payload.get("pages"), "Wikipedia pages")
    return [_wikipedia_document(provider, _require_dict(item, "Wikipedia page")) for item in pages]


def _registry_ids(record: dict[str, JsonValue]) -> dict[str, str]:
    """Offer registry links only for unambiguous, non-deprecated identifiers."""
    claims = as_dict(record.get("claims")) or {}
    result = {}
    for prop, key, pattern in (
        ("P1278", "lei", r"[A-Z0-9]{20}"),
        ("P5531", "cik", r"[0-9]{1,10}"),
        ("P1297", "ein", r"[0-9]{2}-?[0-9]{7}"),
    ):
        candidates = set()
        for entry in as_list(claims.get(prop)) or []:
            if not isinstance(entry, dict) or entry.get("rank") == "deprecated":
                continue
            snak = as_dict(entry.get("mainsnak")) or {}
            value = (as_dict(snak.get("datavalue")) or {}).get("value")
            if isinstance(value, str) and re.fullmatch(pattern, value):
                if key == "ein":
                    digits = value.replace("-", "")
                    value = f"{digits[:2]}-{digits[2:]}"
                candidates.add(value.zfill(10) if key == "cik" else value)
        if len(candidates) == 1:
            result[key] = candidates.pop()
    return result


def _operators(record: dict[str, JsonValue]) -> Iterator[str]:
    """Only whole-entity operator claims without an end date or a future start."""
    claims = as_dict(record.get("claims")) or {}
    today = datetime.now(UTC).date().isoformat()
    for entry in as_list(claims.get("P137")) or []:
        if not isinstance(entry, dict) or entry.get("rank") not in ("normal", "preferred"):
            continue
        qualifiers = as_dict(entry.get("qualifiers")) or {}
        if qualifiers.keys() - {"P580"}:
            continue
        starts = as_list(qualifiers.get("P580")) or []
        if starts:
            first = as_dict(starts[0]) or {}
            start = as_dict((as_dict(first.get("datavalue")) or {}).get("value")) or {}
            raw = start.get("time")
            if (
                len(starts) > 1
                or not isinstance(raw, str)
                or not raw.startswith("+")
                or raw[1:11] > today
            ):
                continue
        snak = as_dict(entry.get("mainsnak")) or {}
        data = as_dict(snak.get("datavalue")) or {}
        item = (as_dict(data.get("value")) or {}).get("id")
        if isinstance(item, str) and re.fullmatch(r"Q[1-9][0-9]*", item):
            yield item


def _snak_value(entry: dict[str, JsonValue]) -> JsonValue | None:
    snak = as_dict(entry.get("mainsnak")) or {}
    return (as_dict(snak.get("datavalue")) or {}).get("value")


def _qualifier_date(snaks: list[JsonValue]) -> str | None:
    """The ISO date of a qualifier's first value, or None when it states none."""
    first = as_dict(snaks[0]) or {} if snaks else {}
    value = as_dict((as_dict(first.get("datavalue")) or {}).get("value")) or {}
    time = value.get("time")
    return time[1:11] if isinstance(time, str) and time[:1] == "+" else None


def _standing(
    entries: list[JsonValue], today: str, *, strict: bool = True
) -> list[dict[str, JsonValue]] | None:
    """Statements that hold today, or None when one carries a qualifier this reader ignores.

    With ``strict`` off, qualifiers other than start and end dates are ignored; an identifier
    value does not change meaning with a qualifier such as the name it was derived from.

    A deprecated statement, one whose end date has passed (or is unreadable), and one that
    has not started are not standing. A preferred statement outranks normal ones.
    """
    kept: list[dict[str, JsonValue]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("rank") not in ("normal", "preferred"):
            continue
        qualifiers = as_dict(entry.get("qualifiers")) or {}
        if strict and qualifiers.keys() - {"P580", "P582"}:
            return None
        starts = [_qualifier_date([s]) for s in as_list(qualifiers.get("P580")) or []]
        ends = [_qualifier_date([e]) for e in as_list(qualifiers.get("P582")) or []]
        if any(day is None or day > today for day in starts):
            continue
        if any(day is None or day <= today for day in ends):
            continue
        kept.append(entry)
    preferred = [entry for entry in kept if entry.get("rank") == "preferred"]
    return preferred or kept


def _country_ids(record: dict[str, JsonValue]) -> dict[str, str]:
    """The ISO code and the single current capital a statement set states, when unambiguous."""
    claims = as_dict(record.get("claims")) or {}
    today = datetime.now(UTC).date().isoformat()
    codes: set[str] = set()
    for entry in _standing(as_list(claims.get("P297")) or [], today, strict=False) or []:
        code = _snak_value(entry)
        if isinstance(code, str) and re.fullmatch(r"[A-Z]{2}", code):
            codes.add(code)
    capitals: set[str] = set()
    for entry in _standing(as_list(claims.get("P36")) or [], today) or []:
        target = as_dict(_snak_value(entry)) or {}
        item = target.get("id")
        if isinstance(item, str) and re.fullmatch(r"Q[1-9][0-9]*", item):
            capitals.add(item)
    result: dict[str, str] = {}
    if len(codes) == 1:
        result["country_iso2"] = next(iter(codes))
        if len(capitals) == 1:
            result["capital_wikidata"] = next(iter(capitals))
    return result


def _wikidata_entity(provider: str, record: dict[str, JsonValue], language: str) -> Entity:
    entity_id = string_value(record.get("id")) or "entity"
    labels = as_dict(record.get("labels")) or {}
    descriptions = as_dict(record.get("descriptions")) or {}
    label_record = as_dict(labels.get(language)) or {}
    description_record = as_dict(descriptions.get(language)) or {}
    name = string_value(label_record.get("value")) or string_value(record.get("label")) or entity_id
    return Entity(
        id=primitive_id(provider, entity_id),
        provider=provider,
        title=name,
        name=name,
        entity_type="wikidata_entity",
        summary=string_value(description_record.get("value"))
        or string_value(record.get("description")),
        url=f"https://www.wikidata.org/wiki/{entity_id}",
        identifiers={"wikidata": entity_id, **_registry_ids(record), **_country_ids(record)},
        attributes={**record, "operator_ids": list[JsonValue](dict.fromkeys(_operators(record)))},
    )


def wikidata_entities(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Wikidata data")
    language = string_value(options.get("language")) or "en"
    if capability == "entities.get":
        return [
            _wikidata_entity(
                provider, _require_dict(payload.get("entity"), "Wikidata entity"), language
            )
        ]
    entities = _require_list(payload.get("entities"), "Wikidata entities")
    return [
        _wikidata_entity(provider, _require_dict(item, "Wikidata entity"), language)
        for item in entities
    ]


def register(registry: PrimitiveMapperRegistry) -> None:
    registry.register("hackernews", "feed.list", hackernews_items)
    registry.register("hackernews", "items.get", hackernews_items)
    registry.register("hackernews", "search", hackernews_items)
    registry.register("hackernews", "users.get", hackernews_user)
    registry.register("wordpress", "posts.search", wordpress_posts)
    registry.register("wordpress", "posts.get", wordpress_posts)
    registry.register("wordpress", "pages.get", wordpress_posts)
    registry.register("wordpress", "pages.search", wordpress_posts)
    registry.register("wordpress", "terms.list", wordpress_terms)
    registry.register("wikipedia", "pages.search", wikipedia_pages)
    registry.register("wikipedia", "pages.get", wikipedia_pages)
    registry.register("wikidata", "entities.search", wikidata_entities)
    registry.register("wikidata", "entities.get", wikidata_entities)
