"""Shared data-domain taxonomy for providers, tasks, docs, and agents."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from pergamon.providers.base import SourceAdapter

PORTAL_CATEGORY = "Data catalogs"


class CategoryInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    icon: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    description: str = Field(min_length=1)
    keywords: tuple[str, ...] = Field(min_length=1)
    example_question: str = Field(min_length=1)
    providers: tuple[str, ...] = ()


class CategorySummary(BaseModel):
    name: str
    icon: str
    description: str
    keywords: list[str]
    example_question: str
    provider_count: int = Field(ge=0)
    operation_count: int = Field(ge=0)
    sample_providers: list[str]


_CATEGORIES = TypeAdapter(tuple[CategoryInfo, ...])


@lru_cache
def _catalog() -> tuple[CategoryInfo, ...]:
    path = resources.files("pergamon.data").joinpath("categories.json")
    payload = TypeAdapter(dict[str, object]).validate_json(path.read_bytes())
    raw = payload.get("categories")
    categories = _CATEGORIES.validate_python(raw)
    seen: set[str] = set()
    names: set[str] = set()
    for category in categories:
        if category.name in names:
            raise ValueError(f"Duplicate category name: {category.name}")
        names.add(category.name)
        for provider in category.providers:
            if provider in seen:
                raise ValueError(f"Provider appears in multiple categories: {provider}")
            seen.add(provider)
    if PORTAL_CATEGORY not in names:
        raise ValueError(f"Missing portal category: {PORTAL_CATEGORY}")
    return categories


def categories() -> tuple[CategoryInfo, ...]:
    return _catalog()


def _provider_map() -> dict[str, str]:
    return {
        provider: category.name
        for category in categories()
        for provider in category.providers
    }


def category_for(provider_id: str) -> str | None:
    found = _provider_map().get(provider_id)
    if found is not None:
        return found
    if provider_id.startswith("portal-"):
        return PORTAL_CATEGORY
    return None


def category_info(name: str) -> CategoryInfo | None:
    return next((category for category in categories() if category.name == name), None)


def category_icon(name: str) -> str:
    info = category_info(name)
    return info.icon if info else "data"


def provider_categories() -> dict[str, str]:
    """Every explicitly classified provider, keyed by provider id."""
    return dict(_provider_map())


def category_summaries(adapters: Iterable[SourceAdapter]) -> list[CategorySummary]:
    provider_counts: Counter[str] = Counter()
    operation_counts: Counter[str] = Counter()
    examples: dict[str, list[str]] = {}
    known = {category.name for category in categories()}
    for adapter in adapters:
        provider = adapter.provider_id
        category = category_for(provider)
        if category is None:
            raise ValueError(f"Provider has no category: {provider}")
        provider_counts[category] += 1
        operation_counts[category] += len(adapter.descriptor.capabilities)
        examples.setdefault(category, [])
        if len(examples[category]) < 5:
            examples[category].append(provider)
    if set(provider_counts) - known:
        raise ValueError("Unknown provider category")
    return [
        CategorySummary(
            name=category.name,
            icon=category.icon,
            description=category.description,
            keywords=list(category.keywords),
            example_question=category.example_question,
            provider_count=provider_counts[category.name],
            operation_count=operation_counts[category.name],
            sample_providers=examples.get(category.name, []),
        )
        for category in categories()
    ]
