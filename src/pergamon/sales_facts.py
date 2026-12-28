"""Which sources hold a fact about a company, and what each one cannot prove.

Lexical search misses questions such as "how many square feet is the warehouse", because no
source describes itself in those words. This map connects the question to the source. It also
lists facts Pergamon does not cover, so an agent can say so rather than guess. A question about
one of those gets that answer in place of tools that only share a word with it.

Patterns in the data file can name a word list in braces, such as ``{state}``. The file holds the
lists under ``words``. ``{product}`` is every business system that the job ad reader knows and
``{website_product}`` every one that the website reader knows, taken from their own files.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, Field


class SalesFact(BaseModel, frozen=True, extra="forbid"):
    id: str = Field(
        pattern=r"^[a-z_]+$", description="Callers save it, so it never changes or goes away"
    )
    former_ids: tuple[str, ...] = Field(
        default=(), description="Names this fact had for a time in an earlier revision"
    )
    label: str
    ask: str = Field(description="An example question")
    routes: tuple[str, ...] = Field(min_length=1, description="provider:capability, best first")
    needs: str | None = Field(default=None, description="A free setting this source requires")
    limits: str
    match: tuple[str, ...] = Field(min_length=1, exclude=True)
    exclude: str | None = Field(default=None, exclude=True)

    def matches(self, question: str) -> bool:
        return _asks(question, self.match, self.exclude)


class NotCovered(BaseModel, frozen=True, extra="forbid"):
    id: str = Field(pattern=r"^[a-z_]+$")
    label: str
    source: str = Field(description="Who holds the fact, or why nobody publishes it")
    ask: str = Field(description="An example question")
    instead: tuple[str, ...] = Field(
        default=(), description="provider:capability that gives something near, best first"
    )
    help: str | None = Field(default=None, description="What those tools can tell you")
    match: tuple[str, ...] = Field(min_length=1, exclude=True)
    exclude: str | None = Field(default=None, exclude=True)

    def matches(self, question: str) -> bool:
        return _asks(question, self.match, self.exclude)


class FactMap(BaseModel, frozen=True, extra="forbid"):
    words: dict[str, str] = Field(default_factory=dict, exclude=True)
    facts: tuple[SalesFact, ...]
    not_covered: tuple[NotCovered, ...]


def _data(name: str) -> bytes:
    return resources.files("pergamon.data").joinpath(name).read_bytes()


# Product names that are plain words, so "track our trucks" is not a question about Track.
_PLAIN_WORDS = frozenset(
    "aptly avail barefoot breeze chronos dispatch docket enumerate hospitable phrase playbook "
    "roller streamline summit timmy track vault vms windsurfer zip".split()
) | {"ball button", "book it now", "building engines", "four forces", "upper hand"}


@lru_cache
def _products() -> dict[str, str]:
    """Names of business systems. A name that is also a word counts only with its capital."""
    ads: set[str] = set()
    exact: set[str] = set()
    for category in json.loads(_data("job_tools_patterns.json"))["categories"].values():
        for product in category["products"]:
            names = {product["name"], *product.get("names", ())}
            (exact if product.get("cased") else ads).update(names)
    signs = json.loads(_data("company_sites_signatures.json"))
    sites = {product["product"] for product in signs["products"]}
    sites.update(name for group in signs["not_covered"] for name in group["products"])

    def any_of(names: set[str], *extra: str) -> str:
        words = {name for name in names if name.casefold() in _PLAIN_WORDS}
        free, cased = (
            "|".join(re.escape(n) for n in sorted(group, key=lambda n: (-len(n), n)))
            for group in (names - exact - words, (names & exact) | words)
        )
        return "(?:" + "|".join(filter(None, (free, *extra, cased and f"(?-i:{cased})"))) + ")"

    return {
        "product": any_of(ads | exact | sites, "epic", "workday"),
        "website_product": any_of(sites, "epic", "mychart", "appfolio", "yardi"),
    }


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> re.Pattern[str]:
    def fill(found: re.Match[str]) -> str:
        name = found[1]
        return _products().get(name) or f"(?:{fact_map().words[name]})"

    # A word list may use another one, but not deeper.
    for _ in range(2):
        pattern = re.sub(r"\{([a-z_]+)\}", fill, pattern)
    return re.compile(pattern, re.I)


def _asks(question: str, match: tuple[str, ...], exclude: str | None) -> bool:
    if exclude and _compiled(exclude).search(question):
        return False
    return any(_compiled(pattern).search(question) for pattern in match)


@lru_cache
def fact_map() -> FactMap:
    return FactMap.model_validate_json(_data("sales_facts.json"))


def _question(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 500 else ""


def matching_facts(question: str) -> list[SalesFact]:
    text = _question(question)
    return [fact for fact in fact_map().facts if fact.matches(text)] if text else []


def matching_gaps(question: str) -> list[NotCovered]:
    """Facts in this question that no source of Pergamon holds."""
    text = _question(question)
    return [gap for gap in fact_map().not_covered if gap.matches(text)] if text else []


def fact_routes(question: str, ready: Callable[[str], bool] | None = None) -> list[str]:
    """Best source for each matching fact first, then the alternates.

    With ``ready``, a source that lacks a local setting goes behind the alternates of its fact.
    """
    found = [
        sorted(fact.routes, key=lambda route: ready is not None and not ready(route))
        for fact in matching_facts(question)
    ]
    routes = [r[i] for i in range(max(map(len, found), default=0)) for r in found if i < len(r)]
    return list(dict.fromkeys(routes))


def other_routes(route: str) -> list[str]:
    """Operations of other publishers that hold the same fact as this one."""
    provider = route.partition(":")[0]
    return list(
        dict.fromkeys(
            other
            for fact in fact_map().facts
            if route in fact.routes
            for other in fact.routes
            if other.partition(":")[0] != provider
        )
    )
