"""Which sources hold a fact about a company, and what each one cannot prove.

Lexical search misses questions such as "how many square feet is the warehouse", because no
source describes itself in those words. This map connects the question to the source. It also
lists facts Pergamon does not cover, so an agent can say so rather than guess.
"""

from __future__ import annotations

import re
from functools import lru_cache
from importlib import resources

from pydantic import BaseModel, Field


class SalesFact(BaseModel, frozen=True, extra="forbid"):
    id: str = Field(pattern=r"^[a-z_]+$")
    label: str
    ask: str = Field(description="An example question")
    routes: tuple[str, ...] = Field(min_length=1, description="provider:capability, best first")
    needs: str | None = Field(default=None, description="A free setting this source requires")
    limits: str
    match: tuple[str, ...] = Field(min_length=1, exclude=True)
    exclude: str | None = Field(default=None, exclude=True)

    def matches(self, question: str) -> bool:
        if self.exclude and _compiled(self.exclude).search(question):
            return False
        return any(_compiled(pattern).search(question) for pattern in self.match)


class NotCovered(BaseModel, frozen=True, extra="forbid"):
    id: str
    label: str
    source: str


class FactMap(BaseModel, frozen=True, extra="forbid"):
    facts: tuple[SalesFact, ...]
    not_covered: tuple[NotCovered, ...]


@lru_cache
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.I)


@lru_cache
def fact_map() -> FactMap:
    path = resources.files("pergamon.data").joinpath("sales_facts.json")
    return FactMap.model_validate_json(path.read_bytes())


def matching_facts(question: str) -> list[SalesFact]:
    text = " ".join(question.split())
    if not text or len(text) > 500:
        return []
    return [fact for fact in fact_map().facts if fact.matches(text)]


def fact_routes(question: str) -> list[str]:
    """Best source for each matching fact first, then the alternates."""
    found = [fact.routes for fact in matching_facts(question)]
    routes = [r[i] for i in range(max(map(len, found), default=0)) for r in found if i < len(r)]
    return list(dict.fromkeys(routes))
