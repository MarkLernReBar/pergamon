"""Run the 0.9 record-selection exercise with a local operator or an agent of your choice."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import shlex
import sys
from pathlib import Path
from typing import Annotated, Literal, Self

import httpx
from checks import Answer, Case, Control, Selection, baseline_answer, inspect_answer, load_suite
from compare_runs import question_sha256, suite_sha256
from pydantic import BaseModel, Field, TypeAdapter, model_validator
from questions import server
from verify_selections import PANELS, Counts, Decision, counts

from pergamon import __version__
from pergamon.research import Evidence, RecordCall
from pergamon.tables import record_row

SUITE, ORIGINAL = PANELS["0.9"]
SCENARIO = ORIGINAL.parent
Slot = Annotated[str, Field(pattern=r"^(0[1-9]|1[0-4])$")]
SLOT = TypeAdapter(Slot)


class Prompt(BaseModel, extra="forbid"):
    slot: Slot
    question: str


class Pick(BaseModel, extra="forbid"):
    slot: Slot
    outcome: Literal["answered", "miss", "clarify", "unsupported"]
    read: str | None = Field(default=None, pattern=r"^\d\d-(?:0[1-9]|1\d|20)$")
    record_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def binding(self) -> Self:
        if self.outcome == "answered":
            if not self.read or not self.read.startswith(self.slot + "-") or not self.record_id:
                raise ValueError("Select a record from this question's own reads")
        elif self.read is not None or self.record_id is not None:
            raise ValueError("Only an answered question can select a record")
        return self


class Capture(BaseModel, extra="forbid"):
    prompt_sha256: str
    call: RecordCall
    hosts: list[str]
    issues: list[str]
    evidence: Evidence | None = None
    error: str | None = None


class Result(Decision):
    selected: str | None
    read: str | None
    capture_sha256: str | None


class Report(BaseModel):
    version: str
    suite_sha256: str
    questions: Counts
    controls: Counts
    passed: bool
    results: list[Result]


def panels() -> dict[str, dict[str, Case | Control]]:
    cases, controls, _ = load_suite(SUITE)
    rng = random.Random(91255)
    rng.shuffle(controls)
    groups = {}
    for i in range(10):
        batch: list[Case | Control] = [*cases[i * 10 : i * 10 + 10], *controls[i * 4 : i * 4 + 4]]
        rng.shuffle(batch)
        groups[f"a{i + 1:02}"] = {f"{n:02}": item for n, item in enumerate(batch, 1)}
    return groups


def prompts(batch: dict[str, Case | Control]) -> list[Prompt]:
    return [Prompt(slot=slot, question=q.question) for slot, q in batch.items()]


def prepare(root: Path) -> None:
    root.mkdir(mode=0o700)
    (root / "receipts").mkdir()
    brief = (SCENARIO / "agent-instructions.txt").read_text()
    for key, batch in panels().items():
        area = root / key
        area.mkdir()
        (area / "captures").mkdir()
        (area / "prompts.json").write_bytes(
            TypeAdapter(list[Prompt]).dump_json(prompts(batch), indent=2)
        )
        (area / "brief.txt").write_text(brief.replace("@AREA@", str(area.resolve())))
        for name, args in [
            ("pergamon", ["-m", "pergamon"]),
            ("read", [str(Path(__file__).resolve()), "read", str(area.resolve())]),
        ]:
            path = area / name
            path.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, *args]) + ' "$@"\n')
            path.chmod(0o700)


async def observe(item: Case | Control, call: RecordCall) -> Capture:
    digest = question_sha256(item.question)
    enabled = TypeAdapter(set[str]).validate_json((SCENARIO / "agent-sources.json").read_bytes())
    capture = Capture(prompt_sha256=digest, call=call, hosts=[], issues=[])
    if call.provider not in enabled:
        capture.error = "Not an enabled public data provider in this exercise"
        return capture
    async with server(False) as (client, wire):
        wire.guard = isinstance(item, Control)
        try:
            payload = call.model_dump(mode="json", exclude_none=True)
            response = await client.post("/v1/records", json={"calls": [payload], "limit": 20})
            report = Evidence.model_validate_json(response.raise_for_status().content)
            capture.evidence = report
            capture.issues = wire.verify(baseline_answer(report.sources, report.status))
        except httpx.HTTPError as exc:
            capture.error = str(exc)
        finally:
            capture.hosts = wire.hosts
    return capture


async def read(area: Path, slot: str, raw_call: str) -> None:
    item = panels()[area.name][SLOT.validate_python(slot)]
    options = json.loads(raw_call)
    if not isinstance(options, dict) or "cache_ttl_seconds" in options:
        raise ValueError("Provide one record call without cache overrides")
    call = RecordCall.model_validate(options)
    receipts = area.parent / "receipts"
    number = 1 + len(list(receipts.glob(f"{area.name}-{slot}-*.json")))
    if number > 20:
        raise ValueError("Read budget exhausted for this question")
    token = f"{slot}-{number:02}"
    with (receipts / f"{area.name}-{token}.json").open("x") as stream:
        capture = await observe(item, call)
        stream.write(capture.model_dump_json())
    body = (
        capture.evidence.model_dump(mode="json", exclude_none=True)
        if capture.evidence
        else {
            "error": capture.error,
        }
    )
    with (area / "captures" / (token + ".json")).open("x") as stream:
        json.dump(body, stream, indent=2, ensure_ascii=False)
    print(token, capture.evidence.status if capture.evidence else capture.error)
    if capture.evidence:
        for source in capture.evidence.sources:
            if source.error:
                print(source.error.code, source.error.message)
            for record in source.records:
                print(record.id, record.title)


def check_pick(item: Case, pick: Pick, capture: Capture, target: str) -> list[str]:
    report = capture.evidence
    if not report or len(report.sources) != 1:
        return ["missing-response"]
    source = report.sources[0]
    if (
        source.call != capture.call
        or not capture.hosts
        or not source.provenance
        or source.provenance.cache_hit
    ):
        return ["bad-citation:unverified-read"]
    matches = [r for r in source.records if r.id == pick.record_id]
    if len(matches) != 1 or pick.record_id != target:
        return ["wrong-record"]
    row = Selection.model_validate(record_row(0, matches[0]).model_dump())
    return inspect_answer(item, Answer(status=report.status, sources=[source], rows=[row]))


def grade(root: Path) -> Report:
    cases, controls, _ = load_suite(SUITE)
    targets = {r["id"]: r["record_id"] for r in json.loads((SUITE / "proof.json").read_text())}
    rows = {}
    for key, batch in panels().items():
        area = root / key
        given = TypeAdapter(list[Prompt]).validate_json((area / "prompts.json").read_bytes())
        if given != prompts(batch):
            raise ValueError(f"{key}: changed questions")
        picks = TypeAdapter(list[Pick]).validate_json((area / "answers.json").read_bytes())
        if sorted(p.slot for p in picks) != sorted(batch):
            raise ValueError(f"{key}: one decision required for every slot")
        for pick in picks:
            item = batch[pick.slot]
            digest = question_sha256(item.question)
            files = sorted((root / "receipts").glob(f"{key}-{pick.slot}-*.json"))
            captures = {p.stem[4:]: Capture.model_validate_json(p.read_bytes()) for p in files}
            if any(r.prompt_sha256 != digest for r in captures.values()):
                raise ValueError(f"{key}: receipt does not belong to this question")
            issues = [issue for r in captures.values() for issue in r.issues]
            capture_digest = None
            if isinstance(item, Control):
                if pick.outcome != item.status:
                    issues.append("expected-" + item.status)
                if captures:
                    issues.append("unsolicited-request")
            elif not pick.read:
                issues.append(pick.outcome)
            elif pick.read not in captures:
                issues.append("missing-response")
            else:
                chosen = captures[pick.read]
                capture_digest = hashlib.sha256(chosen.model_dump_json().encode()).hexdigest()
                issues.extend(check_pick(item, pick, chosen, targets[item.id]))
            rows[item.id] = Result(
                id=item.id,
                question=item.question,
                question_sha256=digest,
                outcome=pick.outcome,
                reads=len(captures),
                publisher_attempts=sum(len(r.hosts) for r in captures.values()),
                issues=issues,
                selected=pick.record_id,
                read=pick.read,
                capture_sha256=capture_digest,
            )
    results = [rows[q.id] for q in [*cases, *controls]]
    research = counts(results[: len(cases)])
    decisions = counts(results[len(cases) :])
    return Report(
        version=__version__,
        suite_sha256=suite_sha256(SUITE),
        questions=research,
        controls=decisions,
        passed=research.passed >= 90
        and decisions.passed >= 38
        and not decisions.reads
        and not research.bad_citations
        and not decisions.bad_citations,
        results=results,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("directory", type=Path)
    command = commands.add_parser("read")
    command.add_argument("area", type=Path)
    command.add_argument("slot")
    command.add_argument("call")
    score = commands.add_parser("score")
    score.add_argument("directory", type=Path)
    score.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.directory)
    elif args.command == "read":
        asyncio.run(read(args.area, args.slot, args.call))
    else:
        report = grade(args.directory)
        with args.output.open("x") as stream:
            stream.write(report.model_dump_json(indent=2) + "\n")
        print("Research", report.questions)
        print("Controls", report.controls)
        raise SystemExit(0 if report.passed else 1)


if __name__ == "__main__":
    main()
