"""Check the recorded agent selections offline, or repeat selected public record reads."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from checks import Answer, Case, Control, Selection, inspect_answer, load_suite, public_link
from compare_runs import question_sha256, suite_sha256
from pydantic import BaseModel, Field, JsonValue, ValidationError
from questions import server

from pergamon.research import Evidence, RecordCall
from pergamon.tables import record_row

HERE = Path(__file__).parent
SUITE = HERE / "holdout"
DATA = HERE.parents[1] / "docs/benchmarks/0.6/agent-records.json"
PANELS = {
    "0.6": (SUITE, DATA),
    "0.9": (HERE / "transfer", DATA.parents[1] / "0.9/agent-records.json"),
}
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Decision(BaseModel, extra="forbid"):
    id: str
    question: str
    question_sha256: Digest
    outcome: Literal["answered", "clarify", "unsupported", "miss"]
    reads: int = Field(ge=0, le=20)
    publisher_attempts: int = Field(ge=0)
    issues: list[str]


class Choice(Decision):
    outcome: Literal["answered"]
    call: RecordCall
    selected: str = Field(min_length=1)
    response_sha256: Digest
    fetched_at: datetime
    hosts: list[str] = Field(min_length=1)
    source_urls: list[str] = Field(min_length=1)
    license: str = Field(min_length=1)
    attribution: str = Field(min_length=1)
    fields: dict[str, JsonValue]
    excerpts: list[str] = Field(default_factory=list)


class Counts(BaseModel, extra="forbid"):
    total: int
    passed: int
    reads: int
    publisher_attempts: int
    bad_citations: int


class Trial(BaseModel, extra="forbid"):
    version: str
    suite_sha256: Digest
    assessment: Literal["agent-record-selection-v1"]
    wheel_sha256: Digest
    instruction_sha256: Digest
    captured_sha256: Digest
    agent: str
    sessions: int
    questions: Counts
    controls: Counts
    results: list[Choice | Decision]


def counts(items: list[Choice | Decision]) -> Counts:
    return Counts(
        total=len(items),
        passed=sum(not row.issues for row in items),
        reads=sum(row.reads for row in items),
        publisher_attempts=sum(row.publisher_attempts for row in items),
        bad_citations=sum(i.startswith("bad-citation:") for row in items for i in row.issues),
    )


def problems(prompt: Case | Control, row: Decision) -> list[str]:
    """The expected publisher and every requested fact must agree on this single record."""
    if isinstance(prompt, Control):
        issues = [] if row.outcome == prompt.status else ["expected-" + prompt.status]
        if row.reads or row.publisher_attempts:
            issues.append("unsolicited-request")
        return issues
    if not isinstance(row, Choice):
        return ["missing-record"] if row.outcome == "answered" else [row.outcome]
    (expected,) = prompt.expect
    if (
        not row.reads
        or not row.publisher_attempts
        or not row.fetched_at.tzinfo
        or expected.host not in row.hosts
        or not all(public_link(url) for url in row.source_urls)
        or {urlsplit(url).hostname for url in row.source_urls} - set(row.hosts)
        or expected.host not in {urlsplit(url).hostname for url in row.source_urls}
    ):
        return ["bad-citation:source"]
    if not set(row.excerpts) <= {c.path for c in expected.checks if c.op == "contains"}:
        return ["invalid-excerpt"]
    if any(not check.accepts(row.fields.get(check.path)) for check in expected.checks):
        return ["wrong-answer:0"]
    return []


def verify(trial: Trial, suite: Path = SUITE) -> dict[str, tuple[Case, Choice]]:
    cases, controls, _ = load_suite(suite)
    if trial.suite_sha256 != suite_sha256(suite):
        raise ValueError("Suite changed")
    targets = {p["id"]: p["record_id"] for p in json.loads((suite / "proof.json").read_bytes())}
    selected = {}
    for q, r in zip([*cases, *controls], trial.results, strict=True):
        if (
            q.id != r.id
            or q.question != r.question
            or question_sha256(q.question) != r.question_sha256
        ):
            raise ValueError(f"{q.id}: different prompt or order")
        if problems(q, r) != r.issues:
            raise ValueError(f"{q.id}: recorded evidence and grade disagree")
        if isinstance(q, Case) and isinstance(r, Choice) and not r.issues:
            if targets[q.id] != r.selected:
                raise ValueError(f"{q.id}: different record from the witnessed target")
            selected[q.id] = (q, r)
    if counts(trial.results[: len(cases)]) != trial.questions:
        raise ValueError("Research totals disagree")
    if counts(trial.results[len(cases) :]) != trial.controls:
        raise ValueError("Control totals disagree")
    return selected


async def repeat(selected: dict[str, tuple[Case, Choice]], ids: list[str]) -> bool:
    if not set(ids) <= selected.keys() or len(ids) != len(set(ids)):
        raise ValueError("Name each verified research case once. Controls cannot be replayed.")
    ok = True
    async with server(False) as (client, wire):
        for key in ids:
            question, choice = selected[key]
            wire.successful.clear()
            payload = choice.call.model_dump(mode="json", exclude_none=True)
            payload["cache_ttl_seconds"] = 0
            try:
                response = await client.post("/v1/records", json={"calls": [payload], "limit": 20})
                data = Evidence.model_validate_json(response.raise_for_status().content)
                (source,) = data.sources
                matches = [record for record in source.records if record.id == choice.selected]
                rows = [Selection.model_validate(record_row(0, r).model_dump()) for r in matches]
                answer = Answer(status=data.status, sources=data.sources, rows=rows)
                issues = inspect_answer(question, answer) + wire.verify(answer)
                if len(matches) != 1:
                    issues.append("missing-or-duplicate-record")
            except (httpx.HTTPError, ValidationError) as error:
                issues = [type(error).__name__]
            print(key, issues or "verified")
            ok = ok and not issues
    return ok


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", nargs="+", metavar="CASE", help="Re-read these published calls")
    parser.add_argument("--release", choices=PANELS, default="0.6")
    args = parser.parse_args()
    suite, report = PANELS[args.release]
    run = Trial.model_validate_json(report.read_bytes())
    verified = verify(run, suite)
    print("Research", run.questions)
    print("Controls", run.controls)
    if args.live:
        raise SystemExit(0 if asyncio.run(repeat(verified, args.live)) else 1)
