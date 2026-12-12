"""Strict, model-free acceptance checks. The runner never passes a label to the engine."""

from __future__ import annotations

import math
from collections import Counter
from itertools import chain
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, model_validator

from pergamon.research import Record, SourceResult


class Check(BaseModel, extra="forbid"):
    path: str = Field(pattern=r"^(id|kind|title|url|facts|identifiers)(\.[^.]+)*$")
    op: Literal["eq", "contains", "near", "between", "present"]
    value: JsonValue = None
    tolerance: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_operand(self) -> Check:
        if self.op == "near" and (self.tolerance is None or not number(self.value)):
            raise ValueError("near requires a numeric target and tolerance")
        if self.op == "between":
            if not (
                isinstance(self.value, list)
                and len(self.value) == 2
                and all(number(x) for x in self.value)
            ):
                raise ValueError("between requires two numeric bounds")
        if self.op == "contains" and not (isinstance(self.value, str) and self.value.strip()):
            raise ValueError("contains requires a nonempty string")
        if self.op == "eq" and self.value in (None, "", [], {}):
            raise ValueError("eq requires an actual fact")
        return self

    def accepts(self, actual: JsonValue) -> bool:
        if actual is None:
            return False
        if self.op == "present":
            return actual not in ("", [], {})
        if self.op == "contains":
            return isinstance(actual, str) and str(self.value).casefold() in actual.casefold()
        if self.op == "eq":
            return same_value(actual, self.value)
        if not number(actual):
            return False
        if self.op == "near":
            return abs(float(str(actual)) - float(str(self.value))) <= (self.tolerance or 0)
        assert isinstance(self.value, list)
        return float(str(self.value[0])) <= float(str(actual)) <= float(str(self.value[1]))


def number(value: JsonValue) -> bool:
    return type(value) in (float, int) and math.isfinite(float(str(value)))


def same_value(left: JsonValue, right: JsonValue) -> bool:
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(same_value(v, right[k]) for k, v in left.items())
    if number(left) and number(right):
        return left == right
    return type(left) is type(right) and left == right


def resolve(data: JsonValue, path: str) -> JsonValue:
    for key in path.split("."):
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and key.isdigit() and int(key) < len(data):
            data = data[int(key)]
        else:
            return None
    return data


class Expected(BaseModel, extra="forbid"):
    host: str = Field(pattern="^[a-z0-9.-]+$")
    checks: list[Check] = Field(min_length=2)

    @model_validator(mode="after")
    def meaningful(self) -> Expected:
        if not any(c.op in ("eq", "contains", "near") for c in self.checks):
            raise ValueError("No stable fact to match")
        return self


class Prompt(BaseModel, extra="forbid"):
    id: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=300)


class Case(Prompt):
    domain: str = Field(min_length=1)
    expect: list[Expected] = Field(min_length=1)


class Control(Prompt):
    status: Literal["clarify", "unsupported"]


class Pair(BaseModel, extra="forbid"):
    id: str
    left: dict[str, JsonValue]
    right: dict[str, JsonValue]
    same: bool
    reason: str = Field(min_length=1)


def load_suite(path: Path) -> tuple[list[Case], list[Control], list[Pair]]:
    cases = TypeAdapter(list[Case]).validate_json((path / "questions.json").read_bytes())
    controls = TypeAdapter(list[Control]).validate_json((path / "controls.json").read_bytes())
    pairs = TypeAdapter(list[Pair]).validate_json((path / "identities.json").read_bytes())
    prompts = [*cases, *controls]
    if len(set(q.question.casefold().strip() for q in prompts)) != len(prompts):
        raise ValueError("Repeated question")
    if len(set(q.id for q in chain(prompts, pairs))) != len(prompts) + len(pairs):
        raise ValueError("Duplicate case ID")
    if sorted(Counter(q.domain for q in cases).values()) != [10] * 10:
        raise ValueError("Need 100 cases across ten domains")
    if Counter(q.status for q in controls) != {"clarify": 20, "unsupported": 20}:
        raise ValueError("Need 20 ambiguous and 20 unsupported controls")
    if Counter(p.same for p in pairs) != {True: 50, False: 50}:
        raise ValueError("Need 50 same and 50 different pairs")
    return cases, controls, pairs


class Cell(BaseModel):
    value: JsonValue
    source: int = Field(ge=0)
    record_id: str
    path: str = Field(pattern=r"^(id|kind|title|url|facts|identifiers)(\.[^.]+)*$")
    confidence: Literal["direct", "corroborated", "candidate"]


class EvidenceLink(BaseModel):
    status: Literal["match", "unresolved", "different"]
    fields: list[str]


class Selection(BaseModel):
    key: str = ""
    links: dict[str, EvidenceLink] = Field(default_factory=dict)
    conflicts: dict[str, list[Cell]] = Field(default_factory=dict)
    gaps: dict[str, str] = Field(default_factory=dict)
    fields: dict[str, Cell] = Field(min_length=1)

    def primary(self) -> tuple[int, str] | None:
        explicit = self.fields.get("id")
        if explicit and explicit.path == "id" and explicit.confidence != "candidate":
            return explicit.source, explicit.record_id
        bound = {(f.source, f.record_id) for f in self.fields.values() if f.record_id == self.key}
        return next(iter(bound)) if len(bound) == 1 else None

    def eligible(self) -> set[tuple[int, str]]:
        """Only the lead record and an explicitly joined, same-identifier record may score."""
        lead = self.primary()
        if lead is None:
            return set()
        result = {lead}
        for link in self.links.values():
            if link.status != "match":
                continue
            ids = {
                (cell.source, cell.record_id): cell.value
                for name in link.fields
                if (cell := self.fields.get(name))
                and cell.confidence != "candidate"
                and cell.path == "identifiers"
                and isinstance(cell.value, dict)
            }
            for key, group in ids.items():
                if any(
                    group.get(field) and group[field] == ids.get(lead, {}).get(field)
                    for field in ("doi", "pmid", "lei", "ein", "ror", "cik", "siren", "cnpj")
                ):
                    result.add(key)
        return result


class Answer(BaseModel):
    status: str
    sources: list[SourceResult]
    rows: list[Selection]


def public_link(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        return (
            parts.scheme == "https"
            and not parts.username
            and not parts.password
            and "." in host
            and not host.endswith((".invalid", ".localhost", ".local"))
        )
    except ValueError:
        return False


def grounded(source: SourceResult) -> bool:
    p = source.provenance
    return bool(
        source.status == "ok"
        and p
        and p.fetched_at.tzinfo
        and 200 <= p.upstream_status < 300
        and p.source_urls
        and all(public_link(u) for u in p.source_urls)
    )


def matches(expected: Expected, source: SourceResult, record: Record, paths: set[str]) -> bool:
    if not grounded(source) or not source.provenance:
        return False
    hosts = {urlsplit(u).hostname for u in source.provenance.source_urls}
    if expected.host not in hosts:
        return False
    data = record.model_dump(mode="json")
    return all(
        any(c.path == path or c.path.startswith(path + ".") for path in paths)
        and c.accepts(resolve(data, c.path))
        for c in expected.checks
    )


def inspect_answer(case: Case, answer: Answer) -> list[str]:
    """Audit every citation, then grade only the selected lead answers, never a bag of hits."""
    errors: list[str] = []
    if answer.status != "complete":
        errors.append("status:" + answer.status)
    cited: dict[tuple[int, int, str], set[str]] = {}
    for position, row in enumerate(answer.rows):
        eligible = row.eligible()
        if row.gaps or row.conflicts:
            errors.append(f"unresolved:{position}")
        cells = list(row.fields.items())
        cells.extend(
            (f"conflicts.{key}.{i}", cell)
            for key, group in row.conflicts.items()
            for i, cell in enumerate(group)
        )
        for name, cell in cells:
            source = answer.sources[cell.source] if cell.source < len(answer.sources) else None
            records = [r for r in source.records if r.id == cell.record_id] if source else []
            if (
                not source
                or not grounded(source)
                or len(records) != 1
                or cell.value is None
                or (cell.path == "url" and not public_link(str(cell.value)))
                or not same_value(
                    resolve(records[0].model_dump(mode="json"), cell.path), cell.value
                )
            ):
                errors.append(f"bad-citation:{position}/{name}")
                continue
            if (
                position < len(case.expect)
                and cell.confidence != "candidate"
                and (cell.source, cell.record_id) in eligible
                and name in row.fields
            ):
                cited.setdefault((position, cell.source, cell.record_id), set()).add(cell.path)
    for i, expected in enumerate(case.expect):
        found = next(
            (
                (position, idx, rid)
                for (position, idx, rid), paths in cited.items()
                for r in answer.sources[idx].records
                if r.id == rid and matches(expected, answer.sources[idx], r, paths)
            ),
            None,
        )
        if found is None:
            errors.append(f"wrong-answer:{i}")
        else:
            position, idx, rid = found
            cited = {
                key: paths
                for key, paths in cited.items()
                if key[0] != position and key[1:] != (idx, rid)
            }
    return errors


def baseline_answer(sources: list[SourceResult], status: str) -> Answer:
    """Give 0.3 credit for fields in its leading record without supplying any extra inputs."""
    rows: list[Selection] = []
    for index, source in enumerate(sources):
        for record in source.records[:1]:
            fields = {
                k: Cell(value=v, source=index, record_id=record.id, path=k, confidence="direct")
                for k, v in record.model_dump(mode="json", exclude_none=True).items()
                if k in ("id", "kind", "url", "title", "identifiers", "facts")
            }
            rows.append(Selection(fields=fields))
    return Answer(status=status, sources=sources, rows=rows)
