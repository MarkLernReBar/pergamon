"""Score two recorded agent runs against the frozen acceptance cases, offline.

No provider or AI call is made.

Each engine supplies one run file (see docs/comparison.md). The grader is the existing
`checks.py` operators applied to neutral answer entities, so neither engine's response
format is privileged and no expected value is ever shown to an engine.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from checks import (
    Answer,
    Case,
    Control,
    Expected,
    grounded,
    load_suite,
    public_link,
    resolve,
    same_value,
)
from pydantic import BaseModel, Field, JsonValue, ValidationError, model_validator

Outcome = Literal[
    "answered", "clarify", "unsupported", "incomplete", "error", "timeout", "budget_exhausted"
]
Metric = Literal["latency_ms", "tokens", "cost_usd"]
Metering = Literal["measured", "declared_zero", "unmeasured"]
METRICS: tuple[Metric, ...] = ("latency_ms", "tokens", "cost_usd")
RESPONSES: tuple[Outcome, ...] = ("answered", "clarify", "unsupported")
FIELDS = ("id", "kind", "title", "url", "facts", "identifiers")
WIRE_ONLY = ("/outside-run", "/unobserved-url")  # receipt issues about live traffic, not content


class Entity(BaseModel, extra="forbid"):
    """One answer item. Every field present is a claim; `source_urls` are the publisher pages."""

    id: str | None = None
    kind: str | None = None
    title: str | None = None
    url: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)
    facts: dict[str, JsonValue] = Field(default_factory=dict)
    source_urls: list[str] = Field(default_factory=list)


class Attempt(BaseModel, extra="forbid"):
    id: str = Field(min_length=1)
    question_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    outcome: Outcome
    error: str | None = None
    entities: list[Entity] = Field(default_factory=list)
    latency_ms: float | None = Field(default=None, allow_inf_nan=False, ge=0)
    tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, allow_inf_nan=False, ge=0)

    @model_validator(mode="after")
    def failure_is_explained(self) -> Attempt:
        if self.outcome not in RESPONSES and not (self.error or "").strip():
            raise ValueError(f"{self.id}: outcome {self.outcome} needs an error description")
        return self


class Agent(BaseModel, extra="forbid"):
    model: str = Field(min_length=1)
    instructions_sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Budget(BaseModel, extra="forbid"):
    max_turns: int = Field(gt=0)
    max_tool_calls: int = Field(gt=0)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)


class Run(BaseModel, extra="forbid"):
    schema_version: Literal[1] = 1
    engine: str = Field(pattern="^[a-z0-9][a-z0-9-]{0,31}$")
    agent: Agent
    budget: Budget
    suite_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    metering: dict[Metric, Metering]
    attempts: list[Attempt]
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def metered_honestly(self) -> Run:
        """A missing or zero value is allowed only when the run says so for the whole metric."""
        if set(self.metering) != set(METRICS):
            raise ValueError("metering must declare latency_ms, tokens and cost_usd")
        ids = [a.id for a in self.attempts]
        if len(set(ids)) != len(ids):
            raise ValueError("Repeated attempt id")
        for metric, state in self.metering.items():
            values = [getattr(a, metric) for a in self.attempts]
            if state == "unmeasured" and any(v is not None for v in values):
                raise ValueError(f"{metric} is declared unmeasured but has values")
            if state != "unmeasured" and any(v is None for v in values):
                raise ValueError(f"{metric} is {state} but some attempts have no value")
            if state == "declared_zero" and (metric == "latency_ms" or any(values)):
                raise ValueError(f"{metric} cannot be declared zero unless every value is 0")
            if state == "measured":
                for a in self.attempts:
                    value = getattr(a, metric)
                    if metric == "latency_ms" and not value:
                        raise ValueError(f"{a.id}: zero latency is not a measurement")
                    if metric != "latency_ms" and a.outcome in RESPONSES and not value:
                        raise ValueError(f"{a.id}: {metric}=0 on a completed response is free")
        return self


def suite_sha256(suite: Path) -> str:
    """The same digest `questions.py` writes, so exported receipts can be matched to a suite."""
    return hashlib.sha256(
        b"".join((suite / f"{name}.json").read_bytes() for name in ("questions", "controls"))
    ).hexdigest()


def question_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def usable(entity: Entity) -> bool:
    urls = [*entity.source_urls, *([entity.url] if entity.url else [])]
    return bool(entity.source_urls) and all(public_link(u) for u in urls)


def satisfies(expected: Expected, entity: Entity) -> bool:
    """Existing checks.matches rule: publisher host among the cited pages, every check accepted."""
    if not usable(entity):
        return False
    if expected.host not in {urlsplit(u).hostname for u in entity.source_urls}:
        return False
    data = entity.model_dump(mode="json")
    return all(c.accepts(resolve(data, c.path)) for c in expected.checks)


def score(case: Case | Control, attempt: Attempt) -> list[str]:
    """Return the reasons an attempt fails. An empty list is a pass."""
    if isinstance(case, Control):
        issues = [] if attempt.outcome == case.status else [f"outcome:{attempt.outcome}"]
        if attempt.entities:
            issues.append("control-returned-results")
        return issues
    if attempt.outcome != "answered":
        return [f"outcome:{attempt.outcome}"]
    if not attempt.entities:
        return ["no-answer"]
    issues = [f"bad-citation:{i}" for i, e in enumerate(attempt.entities) if not usable(e)]
    leads = attempt.entities[: len(case.expect)]  # lead answers only, never a bag of hits
    used: set[int] = set()
    for i, expected in enumerate(case.expect):
        hit = next(
            (k for k, e in enumerate(leads) if k not in used and satisfies(expected, e)), None
        )
        if hit is None:
            issues.append(f"wrong-answer:{i}")
        else:
            used.add(hit)
    return issues


def load_run(path: Path) -> Run:
    return Run.model_validate_json(path.read_bytes())


def check_pair(a: Run, b: Run, suite: Path) -> None:
    problems = []
    if a.engine == b.engine:
        problems.append("both runs use the same engine label")
    for name in ("agent", "budget", "suite_sha256"):
        if getattr(a, name) != getattr(b, name):
            problems.append(f"{name} differs")
    if a.suite_sha256 != suite_sha256(suite):
        problems.append("suite_sha256 does not match the suite being scored")
    if problems:
        raise ValueError("; ".join(problems))


def align(run: Run, entries: list[Case | Control], subset: bool) -> dict[str, Attempt]:
    """Every selected case needs exactly one attempt. Extra attempts are refused unless --only."""
    by_id = {a.id: a for a in run.attempts}
    wanted = {q.id for q in entries}
    missing, extra = sorted(wanted - by_id.keys()), sorted(by_id.keys() - wanted)
    if missing or (extra and not subset):
        raise ValueError(f"{run.engine}: missing {missing[:5]} extra {extra[:5]} (strict coverage)")
    for q in entries:
        if by_id[q.id].question_sha256 != question_sha256(q.question):
            raise ValueError(f"{run.engine}: {q.id} was not asked the suite question")
    return {q.id: by_id[q.id] for q in entries}


def figures(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "total": round(sum(ordered), 6),
        "median": round(statistics.median(ordered), 6),
        "p95": ordered[math.ceil(len(ordered) * 0.95) - 1],
    }


def summarize(
    run: Run,
    attempts: dict[str, Attempt],
    entries: list[Case | Control],
    rows: dict[str, list[str]],
) -> dict:
    cases = [q for q in entries if isinstance(q, Case)]
    controls = [q for q in entries if isinstance(q, Control)]
    return {
        "agent": run.agent.model_dump(),
        "cases": {"total": len(cases), "passed": sum(not rows[q.id] for q in cases)},
        "controls": {"total": len(controls), "passed": sum(not rows[q.id] for q in controls)},
        "outcomes": dict(Counter(attempts[q.id].outcome for q in entries)),
        "failures": {q.id: rows[q.id] for q in entries if rows[q.id]},
        "metering": run.metering,
        "metrics": {
            m: figures([getattr(attempts[q.id], m) for q in entries])
            if run.metering[m] != "unmeasured"
            else None
            for m in METRICS
        },
    }


def compare(a: Run, b: Run, suite: Path, only: list[str] | None = None) -> dict:
    cases, controls, _ = load_suite(suite)
    entries: list[Case | Control] = [*cases, *controls]
    if only:
        if set(only) - {q.id for q in entries}:
            raise ValueError("Unknown case ID in --only")
        entries = [q for q in entries if q.id in only]
    check_pair(a, b, suite)
    attempts = [align(r, entries, bool(only)) for r in (a, b)]
    graded = [{q.id: score(q, att[q.id]) for q in entries} for att in attempts]
    rows = []
    for q in entries:
        row: dict = {"id": q.id, "kind": "case" if isinstance(q, Case) else "control"}
        for r, att, g in zip((a, b), attempts, graded, strict=True):
            x = att[q.id]
            row[r.engine] = {
                "passed": not g[q.id],
                "outcome": x.outcome,
                "error": x.error,
                "reasons": g[q.id],
                "source_urls": sorted(
                    {u for e in x.entities[: len(getattr(q, "expect", [1]))] for u in e.source_urls}
                ),
            }
        rows.append(row)
    pairs = [(row[a.engine]["passed"], row[b.engine]["passed"]) for row in rows]
    return {
        "suite_sha256": a.suite_sha256,
        "subset": bool(only),
        "agent": a.agent.model_dump(),
        "budget": a.budget.model_dump(),
        "engines": {
            r.engine: summarize(r, att, entries, g)
            for r, att, g in zip((a, b), attempts, graded, strict=True)
        },
        "agreement": {
            "both_passed": sum(x and y for x, y in pairs),
            f"only_{a.engine}": sum(x and not y for x, y in pairs),
            f"only_{b.engine}": sum(y and not x for x, y in pairs),
            "neither": sum(not x and not y for x, y in pairs),
        },
        "rows": rows,
    }


def table(report: dict) -> str:
    names = list(report["engines"])
    lines = ["| | " + " | ".join(names) + " |", "| --- |" + " ---: |" * len(names)]
    for label, key in (("Cases passed", "cases"), ("Controls passed", "controls")):
        lines.append(
            f"| {label} | "
            + " | ".join(
                f"{e[key]['passed']} / {e[key]['total']}" for e in report["engines"].values()
            )
            + " |"
        )
    for metric in METRICS:
        cells = []
        for e in report["engines"].values():
            m = e["metrics"][metric]
            cells.append(f"{m['total']} ({e['metering'][metric]})" if m else "unmeasured")
        lines.append(f"| {metric} total | " + " | ".join(cells) + " |")
    lines.append(f"\nAgreement: {json.dumps(report['agreement'])}")
    return "\n".join(lines)


def assign(target: dict, path: str, value: JsonValue) -> None:
    head, *rest = path.split(".")
    if not rest:
        target[head] = value
        return
    node = target.setdefault(head, {})
    for key in rest[:-1]:
        node = node.setdefault(key, {})
    node[rest[-1]] = value


def export(
    receipts: Path, raw: Path, meta: dict, engine: str, suite: Path
) -> tuple[Run, list[str]]:
    """Map `questions.py` receipts and its `--raw` /v1/ask payloads into the neutral run format."""
    cases, controls, _ = load_suite(suite)
    report = json.loads(receipts.read_text())
    if report.get("suite_sha256") != suite_sha256(suite):
        raise ValueError("Receipts were produced against a different suite")
    receipt_by_id = {r["id"]: r for r in report["results"]}
    notes: list[str] = []
    attempts: list[Attempt] = []
    for q in [*cases, *controls]:
        r = receipt_by_id.get(q.id)
        if r is None:
            raise ValueError(f"No receipt for {q.id}; the receipts are filtered or incomplete")
        entities: list[Entity] = []
        file = raw / f"{q.id}.json"
        answer = (
            Answer.model_validate_json(file.read_bytes())
            if file.exists() and file.stat().st_size
            else None
        )
        if answer is None:
            outcome: Outcome = "error"
            error = "; ".join(r["issues"]) or "no answer payload retained"
        else:
            outcome = {
                "complete": "answered",
                "clarify": "clarify",
                "unsupported": "unsupported",
            }.get(answer.status, "incomplete")
            error = None if outcome in RESPONSES else f"status:{answer.status}"
            for position, row in enumerate(answer.rows):
                lead = row.primary()
                if row.gaps or row.conflicts or lead is None:
                    notes.append(f"{q.id}: row {position} unresolved, not exported")
                    continue
                source = answer.sources[lead[0]] if lead[0] < len(answer.sources) else None
                found = [x for x in source.records if x.id == lead[1]] if source else []
                if source is None or len(found) != 1:
                    notes.append(f"{q.id}: row {position} cites a record that is not returned")
                    continue
                data = found[0].model_dump(mode="json")
                # Same rule as checks.grounded: an unverified source supplies no citation.
                item: dict = {
                    "source_urls": list(source.provenance.source_urls)
                    if grounded(source) and source.provenance
                    else []
                }
                for cell in row.fields.values():
                    if (cell.source, cell.record_id) != lead or cell.confidence == "candidate":
                        continue
                    if same_value(resolve(data, cell.path), cell.value):
                        assign(item, cell.path, cell.value)
                    else:
                        notes.append(
                            f"{q.id}: row {position} {cell.path} does not match its record"
                        )
                entities.append(Entity.model_validate(item))
        attempts.append(
            Attempt(
                id=q.id,
                question_sha256=question_sha256(q.question),
                outcome=outcome,
                error=error,
                entities=entities,
                latency_ms=r["elapsed_ms"],
            )
        )
    run = Run(
        engine=engine,
        agent=Agent.model_validate(meta["agent"]),
        budget=Budget.model_validate(meta["budget"]),
        suite_sha256=suite_sha256(suite),
        metering={"latency_ms": "measured", "tokens": "unmeasured", "cost_usd": "unmeasured"},
        attempts=attempts,
        notes=notes,
    )
    # Parity: the neutral score must agree with the original receipts on content.
    for q, a in zip([*cases, *controls], attempts, strict=True):
        content = [i for i in receipt_by_id[q.id]["issues"] if not i.endswith(WIRE_ONLY)]
        if bool(score(q, a)) != bool(content):
            run.notes.append(
                f"parity: {q.id} receipt {content or 'pass'} neutral {score(q, a) or 'pass'}"
            )
    return run, [n for n in run.notes if n.startswith("parity:")]


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).with_name("cases")
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("compare", help="Score two run files against the suite")
    c.add_argument("run_a", type=Path)
    c.add_argument("run_b", type=Path)
    c.add_argument("--suite", type=Path, default=root)
    c.add_argument("--only", nargs="+")
    c.add_argument("--output", type=Path, required=True)
    e = sub.add_parser("export", help="Convert questions.py receipts and --raw payloads")
    e.add_argument("--receipts", type=Path, required=True)
    e.add_argument("--raw", type=Path, required=True)
    e.add_argument("--meta", type=Path, required=True, help='JSON with "agent" and "budget"')
    e.add_argument("--engine", default="pergamon")
    e.add_argument("--suite", type=Path, default=root)
    e.add_argument("--output", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        if args.command == "export":
            run, parity = export(
                args.receipts, args.raw, json.loads(args.meta.read_text()), args.engine, args.suite
            )
            args.output.write_text(run.model_dump_json(indent=2) + "\n")
            print(f"wrote {len(run.attempts)} attempts, {len(parity)} parity disagreements")
            return 1 if parity else 0
        report = compare(load_run(args.run_a), load_run(args.run_b), args.suite, args.only)
    except (ValueError, ValidationError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
