from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cached_property
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue

from pergamon.alternatives import alternative_name, requested_alternative
from pergamon.contracts import (
    CapabilityDescriptor,
    CapabilityMatch,
    ExecuteRequest,
    NotCoveredMatch,
    ProviderDetail,
    ProviderSummary,
)
from pergamon.errors import (
    CapabilityNotFound,
    InvalidOptions,
    ProviderNotConfigured,
    ProviderNotFound,
)
from pergamon.operation_checks import operation_check
from pergamon.providers.base import SourceAdapter
from pergamon.ranking import (
    CAPABILITY_WEIGHTS,
    PROVIDER_WEIGHTS,
    Document,
    LexicalIndex,
    build_document,
    has_subject_terms,
    normalize,
    query_terms,
)
from pergamon.sales_facts import fact_routes, matching_gaps
from pergamon.taxonomy import category_for

# An exact identifier or display-name hit outranks any lexical score.
_DIRECT_MATCH_SCORE = float("inf")


def _key(text: str) -> str:
    """Separator-insensitive key: ``hacker news`` and ``hackernews`` agree."""
    return normalize(text).replace(" ", "")


# Sources of one narrow subject, and the words of which a question must hold at least one.
_NEEDED_WORDS = {
    "wa-bills": frozenset(("wa", "washington", "wsl")),
    "spaceflightnews": frozenset(
        "space spaceflight spaceflightnews spacecraft spacex rocket rockets nasa esa launch "
        "launches orbit orbital satellite satellites astronaut astronauts moon lunar mars iss "
        "starship snapi aerospace flight".split()
    ),
}


_DATA_WORDS = frozenset(
    "catalog catalogs dataset datasets portal portals socrata ckan dataverse opendatasoft".split()
)


def _asks_for_open_data(words: set[str]) -> bool:
    return {"open", "data"} <= words or not words.isdisjoint(_DATA_WORDS)


class ProviderRegistry:
    def __init__(self, adapters: Iterable[SourceAdapter]) -> None:
        self._adapters: dict[str, SourceAdapter] = {}
        for adapter in adapters:
            if adapter.provider_id in self._adapters:
                raise ValueError(f"Duplicate provider id: {adapter.provider_id}")
            if adapter.descriptor.id != adapter.provider_id:
                raise ValueError(f"Provider descriptor mismatch: {adapter.provider_id}")
            self._adapters[adapter.provider_id] = adapter
        self._provider_index_cache: LexicalIndex | None = None
        self._capability_index_cache: LexicalIndex | None = None
        self._capability_keys: dict[str, tuple[str, str]] = {
            f"{adapter.provider_id}:{capability.id}": (adapter.provider_id, capability.id)
            for adapter in self.all()
            for capability in adapter.descriptor.capabilities
        }

        # An operation that moved still runs under its old ID, but a search finds the new one.
        self._retired = frozenset(
            f"{adapter.provider_id}:{capability}"
            for adapter in self._adapters.values()
            for capability in getattr(adapter, "retired_operations", ())
        )

        # Build normalized names once. The registry now includes many independent
        # publishers that share a capability name, so avoid rescanning every schema.
        self._provider_names: dict[str, set[str]] = {}
        self._operation_names: dict[str, set[str]] = {}
        for adapter in self._adapters.values():
            pid = adapter.provider_id
            for name in (pid, adapter.descriptor.name):
                self._provider_names.setdefault(_key(name), set()).add(pid)
        for key, (pid, cap) in self._capability_keys.items():
            for name in (cap, key):
                normalized = _key(name)
                self._operation_names.setdefault(normalized, set()).add(key)
                if "." in cap:
                    self._provider_names.setdefault(normalized, set()).add(pid)

    def validate(self, call: ExecuteRequest) -> tuple[SourceAdapter, BaseModel]:
        adapter, cap = self.capability(call.provider, call.capability)
        adapter.check_configuration()
        # A misspelled filter must not silently broaden a search.
        unknown = sorted(call.options.keys() - cap.input_model.model_fields.keys())
        if unknown:
            raise InvalidOptions(
                "Unknown capability options",
                details={
                    "unknown": list[JsonValue](unknown),
                    "allowed": list[JsonValue](sorted(cap.input_model.model_fields)),
                },
            )
        options = cap.input_model.model_validate(call.options)
        for field, aliases in adapter.configured_options().items():
            if field in call.options and call.options[field] not in aliases:
                raise InvalidOptions(
                    f"Unknown configured {field}", details={"choices": list[JsonValue](aliases)}
                )
        return adapter, options

    def _offered(self, adapter: SourceAdapter) -> list[CapabilityDescriptor]:
        """The operations of a provider without those that moved."""
        return [
            capability
            for capability in adapter.descriptor.capabilities
            if f"{adapter.provider_id}:{capability.id}" not in self._retired
        ]

    def exact_capability(self, task: str) -> tuple[str, str] | None:
        return self._capability_keys.get(task.lower())

    def all(self) -> list[SourceAdapter]:
        return [self._adapters[key] for key in sorted(self._adapters)]

    def get(self, provider_id: str) -> SourceAdapter:
        try:
            return self._adapters[provider_id]
        except KeyError as exc:
            raise ProviderNotFound(f"Unknown provider: {provider_id}") from exc

    @cached_property
    def _summaries(self) -> dict[str, ProviderSummary]:
        return {
            adapter.provider_id: ProviderSummary(
                id=adapter.descriptor.id,
                name=adapter.descriptor.name,
                description=adapter.descriptor.description,
                homepage=adapter.descriptor.homepage,
                category=category_for(adapter.provider_id),
                license=adapter.descriptor.license,
                attribution=adapter.descriptor.attribution,
                capabilities=[capability.id for capability in adapter.descriptor.capabilities],
            )
            for adapter in self.all()
        }

    def summaries(self) -> list[ProviderSummary]:
        return list(self._summaries.values())

    def detail(self, provider_id: str) -> ProviderDetail:
        adapter = self.get(provider_id)
        summary = self._summaries[provider_id]
        return ProviderDetail(
            **summary.model_dump(),
            capability_schemas=[
                self._capability_match(adapter, cap).as_schema()
                for cap in adapter.descriptor.capabilities
            ],
        )

    @cached_property
    def _domains(self) -> dict[str, list[str]]:
        hosts: dict[str, list[str]] = {}
        for adapter in filter(self._offered, self.all()):
            host = urlsplit(adapter.descriptor.homepage).hostname
            for name in (host, *adapter.discovery_hosts):
                if name:
                    hosts.setdefault(name.removeprefix("www."), []).append(adapter.provider_id)
        return hosts

    def domain_sources(self, query: str) -> list[str] | None:
        """A publisher link restricts discovery to registered domains, without a fetch."""
        match = re.fullmatch(
            r"(?:https?://)?([a-z0-9.-]+[.][a-z]+)(?:[/?#]\S*)?", query.strip(), re.I | re.ASCII
        )
        if match:
            found = self._domains.get(match[1].lower().removeprefix("www."))
            if found:
                return found
        # Dotted operation names still go through normal text discovery.
        return [] if "://" in query else None

    def search(self, query: str, *, limit: int = 20) -> list[ProviderSummary]:
        """Rank providers for a task description, identifier or name.

        Empty queries keep the historical behaviour of listing every provider
        in name order; an exact provider (or capability) identifier always wins
        over lexical relevance.
        """
        if (sources := self.domain_sources(query)) is not None:
            return [self._summaries[pid] for pid in sources[:limit]]
        summaries = self.summaries()
        if not _key(query):
            return sorted(summaries, key=lambda summary: summary.name.casefold())[:limit]

        if query.lower() in self._adapters and limit == 1:
            return [self._summaries[query.lower()]]
        scores = dict(self._rank(query, operations=False))
        direct = self._direct_provider_ids(query)
        ordered: list[tuple[float, str, ProviderSummary]] = []
        for summary in summaries:
            if summary.id in direct:
                ordered.append((_DIRECT_MATCH_SCORE, summary.id, summary))
            elif summary.id in scores:
                ordered.append((scores[summary.id], summary.id, summary))
        if not ordered and not has_subject_terms(query):
            # A query that only says what to do ("search", "get me data") carries
            # no subject to rank; keep the legacy literal scan so those queries
            # still list what they can see.
            return self._legacy_search(query, limit)
        # With the same score, a provider whose operations all moved comes last.
        ordered.sort(
            key=lambda item: (
                -item[0],
                not self._offered(self._adapters[item[1]]),
                item[2].name.casefold(),
            )
        )
        return [summary for _, _, summary in ordered[:limit]]

    def search_capabilities(self, query: str, *, limit: int = 20) -> list[CapabilityMatch]:
        return [
            self._capability_match(*self.capability(provider, capability))
            for provider, capability in self.rank_capabilities(query, limit=limit)
        ]

    def not_covered(self, query: str) -> list[NotCoveredMatch]:
        """Say which fact of the question no source holds. Naming a tool or site skips this."""
        if (
            self.domain_sources(query) is not None
            or self._direct_capability_keys(query)
            or requested_alternative(query)
            or alternative_name(query)
        ):
            return []
        return [
            NotCoveredMatch(
                fact=gap.label,
                source=gap.source,
                instead=[key for key in gap.instead if key in self._capability_keys],
                help=gap.help,
            )
            for gap in matching_gaps(query)
        ]

    def _ready(self, key: str) -> bool:
        if key not in self._capability_keys:
            return False
        try:
            self.get(self._capability_keys[key][0]).check_configuration()
        except ProviderNotConfigured:
            return False
        return True

    def rank_capabilities(
        self, query: str, *, limit: int, facts: bool = True, share: float = 0
    ) -> list[tuple[str, str]]:
        """Rank identifiers without serializing every candidate's option schema.

        Pass ``facts=False`` for wording alone, without the company fact map, and ``share`` to leave
        out sources that score less than that part of the best score. When no source holds
        the fact, only the tools that give something near it are returned.
        """
        if facts and (gaps := self.not_covered(query)):
            near = dict.fromkeys(key for gap in gaps for key in gap.instead)
            return [self._capability_keys[key] for key in near][:limit]
        known = fact_routes(query, self._ready) if facts else []
        if not _key(query):
            return list(self._capability_keys.values())[:limit]

        if (sources := self.domain_sources(query)) is not None:
            return [
                (pid, cap.id) for pid in sources for cap in self.get(pid).descriptor.capabilities
            ][:limit]
        scores = dict(self._rank(query, operations=True))
        direct = self._direct_capability_keys(query)
        for pid in self._provider_names.get(_key(query), ()):
            if pid.startswith("portal-") and _key(query) in {
                _key(pid),
                _key(self.get(pid).descriptor.name),
            }:
                direct.append(f"{pid}:datasets.search")
        ordered: list[tuple[float, str]] = [
            (_DIRECT_MATCH_SCORE if key in direct else score, key) for key, score in scores.items()
        ]
        ordered.extend((_DIRECT_MATCH_SCORE, key) for key in direct if key not in scores)
        if not ordered and not known:
            if not has_subject_terms(query):
                return self._legacy_search_capabilities(query, limit)
            return []
        # Prefer an explicitly named source. For tied scores search before asking for an ID.
        words = set(normalize(query).split())

        def priority(item: tuple[float, str]) -> tuple[float, bool, bool, str]:
            score, key = item
            provider, capability = self._capability_keys[key]
            if provider in words:
                score *= 1.25
            return -score, key in self._retired, capability.endswith(".get"), key

        ordered.sort(key=priority)
        # Open data questions are scored by position, so a score there tells no distance.
        if share and ordered and not _asks_for_open_data(words):
            lowest = -priority(ordered[0])[0] * share
            ordered = [row for row in ordered if -priority(row)[0] >= lowest]
        ranked = [key for _, key in ordered]
        # An exact identifier wins. Otherwise a known company fact goes to the source that holds it.
        if not direct and not requested_alternative(query) and not alternative_name(query):
            held = [key for key in known if key in self._capability_keys]
            ranked = list(dict.fromkeys(held + ranked))
        return [self._capability_keys[key] for key in ranked[:limit]]

    # -- ranking helpers ---------------------------------------------------

    # Rank the large set of shared-schema catalogs separately. A city or university
    # in the question should not change the meaning of a specialty operation.
    @cached_property
    def _portal_index(self) -> LexicalIndex:
        return LexicalIndex(self._provider_documents(portals=True))

    def _rank(self, query: str, *, operations: bool) -> list[tuple[str, float]]:
        if choice := requested_alternative(query):
            key = f"{choice.provider}:{choice.capability}"
            return (
                [(key if operations else choice.provider, 1.0)]
                if key in self._capability_keys
                else []
            )
        if alternative_name(query):
            return []
        words = set(normalize(query).split())
        # Shared legislative terms cannot establish Washington as the jurisdiction, and a blog or
        # a news story is about space only if the question says so.
        without = frozenset(
            provider for provider, needed in _NEEDED_WORDS.items() if words.isdisjoint(needed)
        )
        index = self._capability_index if operations else self._providers_index
        ranked = index.rank(query, without=without)
        if not _asks_for_open_data(words):
            return ranked
        # The indexes have different document frequencies. Interleave by position,
        # so hundreds of same-schema hits can't crowd out specialized sources.
        both = [(key, 1 / (2 * i + 1)) for i, (key, _) in enumerate(ranked)]
        # City and state share "New York". Expand the municipal name only.
        place = normalize(query)
        if "new york city" in place or "city of new york" in place:
            words.add("nyc")
            query = place.replace("new york city", "nyc").replace("city of new york", "nyc")
        for i, (pid, _) in enumerate(self._portal_index.rank(query)):
            score = 1 / (2 * i + 2)
            # Prefer the named portal when all of its distinguishing terms are present.
            identity = set(normalize(self._summaries[pid].name).split()) - {
                "city",
                "of",
                "the",
                "public",
                "open",
                "data",
                "portal",
                "catalog",
                "datasets",
            }
            if identity and identity <= words:
                score += 1
            op = "datasets.search"
            if (
                "rows" in words or "records" in words
            ) and f"{pid}:records.query" in self._capability_keys:
                op = "records.query"
            both.append((f"{pid}:{op}" if operations else pid, score))
        return both

    @property
    def _providers_index(self) -> LexicalIndex:
        if self._provider_index_cache is None:
            self._provider_index_cache = LexicalIndex(self._provider_documents())
        return self._provider_index_cache

    @property
    def _capability_index(self) -> LexicalIndex:
        if self._capability_index_cache is None:
            self._capability_index_cache = LexicalIndex(self._capability_documents())
        return self._capability_index_cache

    def _provider_documents(self, *, portals: bool = False) -> list[Document]:
        documents: list[Document] = []
        for adapter in self.all():
            descriptor, offered = adapter.descriptor, self._offered(adapter)
            if descriptor.id.startswith("portal-") != portals or not offered:
                continue
            documents.append(
                build_document(
                    adapter.provider_id,
                    [
                        (PROVIDER_WEIGHTS["id"], [descriptor.id]),
                        (PROVIDER_WEIGHTS["name"], [descriptor.name]),
                        (PROVIDER_WEIGHTS["description"], [descriptor.description]),
                        (
                            PROVIDER_WEIGHTS["capability_id"],
                            [capability.id for capability in offered],
                        ),
                        (
                            PROVIDER_WEIGHTS["capability_summary"],
                            [capability.summary for capability in offered],
                        ),
                    ],
                )
            )
        return documents

    def _capability_documents(self) -> list[Document]:
        documents: list[Document] = []
        for adapter in self.all():
            descriptor = adapter.descriptor
            if descriptor.id.startswith("portal-"):
                continue
            for capability in self._offered(adapter):
                key = f"{adapter.provider_id}:{capability.id}"
                documents.append(
                    build_document(
                        key,
                        [
                            (CAPABILITY_WEIGHTS["provider_id"], [descriptor.id]),
                            (CAPABILITY_WEIGHTS["provider_name"], [descriptor.name]),
                            (CAPABILITY_WEIGHTS["description"], [descriptor.description]),
                            (CAPABILITY_WEIGHTS["capability_id"], [capability.id]),
                            (CAPABILITY_WEIGHTS["capability_summary"], [capability.summary]),
                        ],
                    )
                )
        return documents

    def _direct_provider_ids(self, query: str) -> set[str]:
        """Providers whose identifier, name or capability id matches exactly."""
        needle = _key(query)
        if not needle:
            return set()
        return self._provider_names.get(needle, set())

    def _direct_capability_keys(self, query: str) -> list[str]:
        needle = _key(query)
        if not needle:
            return []
        # A bare common word ("search") is not an identifier; requiring either
        # several tokens or an explicit separator keeps identifier lookups
        # exact without hijacking ordinary wording.
        identifier_like = len(query_terms(query).concepts) > 1 or any(
            separator in query for separator in (".", "-", "_")
        )
        if not identifier_like:
            return []
        return sorted(self._operation_names.get(needle, set()))

    @staticmethod
    def input_schema(
        adapter: SourceAdapter, capability: CapabilityDescriptor
    ) -> dict[str, JsonValue]:
        schema = capability.input_model.model_json_schema()
        schema["additionalProperties"] = False
        for field, aliases in adapter.configured_options().items():
            if field in schema.get("properties", {}):
                schema["properties"][field]["enum"] = aliases
        return schema

    def _capability_match(
        self, adapter: SourceAdapter, capability: CapabilityDescriptor
    ) -> CapabilityMatch:
        missing = None
        try:
            adapter.check_configuration()
        except ProviderNotConfigured as exc:
            missing = exc.message
        return CapabilityMatch(
            provider=adapter.provider_id,
            configuration_error=missing,
            check=operation_check(adapter.provider_id, capability.id),
            capability=capability.id,
            summary=capability.summary,
            input_schema=self.input_schema(adapter, capability),
        )

    def _legacy_search(self, query: str, limit: int) -> list[ProviderSummary]:
        needle = query.casefold().strip()
        scored: list[tuple[int, ProviderSummary]] = []
        for summary in self.summaries():
            haystacks = [
                summary.id.casefold(),
                summary.name.casefold(),
                summary.description.casefold(),
            ]
            capability_ids = [capability.casefold() for capability in summary.capabilities]
            if haystacks[0].startswith(needle) or haystacks[1].startswith(needle):
                score = 0
            elif any(needle in value for value in haystacks):
                score = 1
            elif any(needle in capability for capability in capability_ids):
                score = 2
            else:
                continue
            scored.append((score, summary))
        scored.sort(key=lambda item: (item[0], item[1].name.casefold()))
        return [summary for _, summary in scored[:limit]]

    def _legacy_search_capabilities(self, query: str, limit: int) -> list[tuple[str, str]]:
        needle = query.casefold().strip()
        matches: list[tuple[str, str]] = []
        for adapter in self.all():
            for capability in self._offered(adapter):
                if needle and not (
                    needle in capability.id.casefold()
                    or needle in capability.summary.casefold()
                    or needle in adapter.descriptor.name.casefold()
                    or needle in adapter.provider_id.casefold()
                ):
                    continue
                if len(matches) >= limit:
                    return matches
                matches.append((adapter.provider_id, capability.id))
        return matches

    def capability(
        self, provider_id: str, capability_id: str
    ) -> tuple[SourceAdapter, CapabilityDescriptor]:
        adapter = self.get(provider_id)
        try:
            return adapter, adapter.capability(capability_id)
        except KeyError as exc:
            raise CapabilityNotFound(
                f"Unknown capability for {provider_id}: {capability_id}"
            ) from exc
