"""Local research scope and evidence requirements, independent of publisher availability."""
from __future__ import annotations

from functools import lru_cache
from importlib import resources
from typing import Literal, Self

from pydantic import BaseModel, Field, TypeAdapter, model_validator


class TaskCoverage(BaseModel, extra="forbid", frozen=True):
    task: str = Field(min_length=1)
    fit: Literal["direct", "partial", "gap", "unrated"]
    operations: tuple[str, ...]
    verify: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_fit(self) -> Self:
        if (self.fit in {"direct", "partial"}) != bool(self.operations):
            raise ValueError("Only direct and partial tasks name starting operations")
        return self


@lru_cache
def _tasks() -> tuple[TaskCoverage, ...]:
    path = resources.files("pergamon.data").joinpath("coverage.json")
    return TypeAdapter(tuple[TaskCoverage, ...]).validate_json(path.read_bytes())


def task_coverage(query: str = "") -> list[TaskCoverage]:
    terms = query.casefold().split()
    matches = []
    for row in _tasks():
        row_text = " ".join((row.task, row.fit, *row.operations, row.verify)).casefold()
        if all(term in row_text for term in terms):
            matches.append(row)
    return matches
