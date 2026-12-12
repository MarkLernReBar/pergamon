"""Free, scoped routes for tasks otherwise associated with commercial services."""

from __future__ import annotations

import re
from functools import lru_cache
from importlib import resources
from typing import Literal

from pydantic import BaseModel, JsonValue, TypeAdapter

EXTRA_NAMES = {"northdata-de": "North Data", "kvk-nl": "KVK", "pricecharting-com": "PriceCharting"}


class Alternative(BaseModel, extra="forbid", frozen=True):
    slugs: tuple[str, ...]
    provider: str
    capability: str
    example: dict[str, JsonValue]
    value: str
    missing: str
    fit: Literal["partial", "adjacent", "gap"]


@lru_cache
def routes() -> tuple[Alternative, ...]:
    path = resources.files("pergamon.data").joinpath("alternatives.json")
    return TypeAdapter(tuple[Alternative, ...]).validate_json(path.read_bytes())


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


@lru_cache
def _index() -> dict[str, Alternative]:
    index = {}
    for route in routes():
        for slug in route.slugs:
            for key in (slug, slug.removesuffix("-com")):
                index[_key(key)] = route
    path = resources.files("pergamon.data").joinpath("provider_catalog.json")
    for entry in TypeAdapter(list[dict[str, JsonValue]]).validate_json(path.read_bytes()):
        if match := index.get(_key(str(entry["slug"]))):
            index[_key(str(entry["name"]))] = match
    for slug, label in EXTRA_NAMES.items():
        index[_key(label)] = index[_key(slug)]
    return index


def alternative(name: str) -> Alternative | None:
    return _index().get(_key(name))


def alternative_name(task: str) -> str | None:
    match = re.fullmatch(
        r"(?:(?:what(?: is|'s)|find|show me) (?:an? )?)?(?:free )?alternatives? (?:to|for) (.+)"
        r"|(.+?) (?:free )?alternatives?",
        task.strip().rstrip("?"),
        re.I,
    )
    return (match[1] or match[2]) if match else None


def requested_alternative(task: str) -> Alternative | None:
    name = alternative_name(task)
    return alternative(name) if name else None
