"""Dated sample outcomes from the public reports bundled with this release."""

from datetime import date
from functools import lru_cache
from importlib import resources
from typing import Literal

from pydantic import BaseModel, Field, TypeAdapter


class OperationCheck(BaseModel, extra="forbid", frozen=True):
    status: Literal["passed", "failed", "blocked"]
    kind: Literal["publisher", "snapshot", "local"]
    checked_on: date
    report: str = Field(
        pattern=r"^[a-zA-Z0-9_-]+([./][a-zA-Z0-9_-]+)*\.jsonl?$",
        description="Path relative to the public docs/ directory. See the named operation.",
    )


@lru_cache(maxsize=1)
def _index() -> dict[str, OperationCheck]:
    path = resources.files("pergamon.data").joinpath("operation_checks.json")
    return TypeAdapter(dict[str, OperationCheck]).validate_json(path.read_bytes())


def operation_check(provider: str, capability: str) -> OperationCheck | None:
    """A missing report is unknown, even if a similar operation passed."""
    return _index().get(f"{provider}:{capability}")
