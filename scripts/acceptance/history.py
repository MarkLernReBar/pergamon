"""Compare local checks.json reports from monitor.py and write a safe-to-publish JSON summary."""

from __future__ import annotations

import argparse
import hashlib
import re
import statistics
import sys
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Literal

import httpx
from additions import Check
from monitor import Report
from pydantic import BaseModel, ConfigDict, Field, ValidationError

SHA256 = r"^[0-9a-f]{64}$"
Host = Annotated[str, Field(pattern=r"^[a-z0-9.-]{1,253}$")]
Failure = Literal["http_status", "transport", "unexpected_shape", "check_failed", "unknown"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(Strict):
    sha256: str = Field(pattern=SHA256)
    version: str = Field(pattern=r"^[0-9A-Za-z.+-]{1,32}$")
    checked_at: datetime


class Timing(Strict):
    """Milliseconds over valid checks only. A failed check contributes no timing."""

    samples: int
    median_ms: float | None
    min_ms: int | None
    max_ms: int | None


class Observation(Strict):
    report: str = Field(pattern=SHA256)
    passed: bool
    records: int
    fresh_ms: int | None
    cached_ms: int | None
    failure: Failure | None


class Operation(Strict):
    provider: str
    capability: str
    rank: int | None
    unranked_reason: str | None
    samples: int
    valid: int
    failed: int
    valid_rate: float
    hosts: list[Host]
    fresh: Timing
    cached: Timing
    observations: list[Observation]


class Comparison(Strict):
    schema_version: Literal[1] = 1
    min_samples: int
    first_checked_at: datetime
    last_checked_at: datetime
    versions: list[str]
    duplicates_ignored: int
    reports: list[Source]
    operations: list[Operation]


def failure_kind(error: str | None) -> Failure:
    """Reduce a raw error string to a category. The string itself is never published."""
    if not error:
        return "unknown"
    if re.fullmatch(r"HTTP \d{3}", error):
        return "http_status"
    exc = getattr(httpx, error, None)
    if isinstance(exc, type) and issubclass(exc, httpx.HTTPError):
        return "transport"
    if error in {"KeyError", "IndexError"}:
        return "unexpected_shape"
    return "check_failed"


def timing(values: list[int]) -> Timing:
    if not values:
        return Timing(samples=0, median_ms=None, min_ms=None, max_ms=None)
    return Timing(
        samples=len(values),
        median_ms=round(statistics.median(values), 1),
        min_ms=min(values),
        max_ms=max(values),
    )


def load(paths: list[Path]) -> tuple[list[tuple[str, Report]], int]:
    """Validate each file with monitor.Report. Count each run once, whatever its copies."""
    runs: dict[tuple[str, datetime], tuple[str, Report]] = {}
    duplicates = 0
    for path in paths:
        raw = path.read_bytes()
        try:
            report = Report.model_validate_json(raw)
        except ValidationError as exc:
            raise ValueError(
                f"{path.name} is not a valid report: {exc.errors()[0]['msg']}"
            ) from exc
        if report.checked_at.tzinfo is None:
            raise ValueError(f"{path.name} has no time zone on checked_at")
        key = (report.version, report.checked_at)
        if key in runs:
            if runs[key][1] != report:
                raise ValueError(f"{path.name} conflicts with another report from the same run")
            duplicates += 1
            continue
        runs[key] = (hashlib.sha256(raw).hexdigest(), report)
    return sorted(runs.values(), key=lambda run: (run[1].checked_at, run[0])), duplicates


def compare(paths: list[Path], min_samples: int) -> Comparison:
    if not paths or min_samples < 1:
        raise ValueError("Give at least one report and a minimum sample size of 1 or more")
    runs, duplicates = load(paths)
    by_operation: dict[tuple[str, str], list[tuple[str, Check]]] = {}
    for digest, report in runs:
        for row in report.checks:
            by_operation.setdefault((row.provider, row.capability), []).append((digest, row))

    operations: list[Operation] = []
    for (provider, capability), rows in by_operation.items():
        good = [row for _, row in rows if row.passed]
        observations = [
            Observation(
                report=digest,
                passed=row.passed,
                records=row.records,
                fresh_ms=row.elapsed_ms if row.passed else None,
                cached_ms=row.cached_ms if row.passed else None,
                failure=None if row.passed else failure_kind(row.error),
            )
            for digest, row in rows
        ]
        operations.append(
            Operation(
                provider=provider,
                capability=capability,
                rank=None,
                unranked_reason=None,
                samples=len(rows),
                valid=len(good),
                failed=len(rows) - len(good),
                valid_rate=round(len(good) / len(rows), 4),
                hosts=sorted({host for row in good for host in row.hosts}),
                fresh=timing([row.elapsed_ms for row in good if row.elapsed_ms is not None]),
                cached=timing([row.cached_ms for row in good if row.cached_ms is not None]),
                observations=observations,
            )
        )

    rate = {(o.provider, o.capability): Fraction(o.valid, o.samples) for o in operations}
    ranked = [o for o in operations if o.samples >= min_samples]
    final = []
    for o in operations:
        if o.samples >= min_samples:
            above = sum(
                rate[(r.provider, r.capability)] > rate[(o.provider, o.capability)] for r in ranked
            )
            o = o.model_copy(update={"rank": above + 1})
        else:
            reason = f"{o.samples} of {min_samples} reports needed"
            o = o.model_copy(update={"unranked_reason": reason})
        final.append(o)
    final.sort(key=lambda o: (o.rank is None, o.rank or 0, o.provider, o.capability))

    return Comparison(
        min_samples=min_samples,
        first_checked_at=runs[0][1].checked_at,
        last_checked_at=runs[-1][1].checked_at,
        versions=sorted({report.version for _, report in runs}),
        duplicates_ignored=duplicates,
        reports=[
            Source(sha256=digest, version=report.version, checked_at=report.checked_at)
            for digest, report in runs
        ],
        operations=final,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path, nargs="+", help="checks.json files from monitor.py")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--min-samples", type=int, default=3)
    args = parser.parse_args()
    try:
        result = compare(args.reports, args.min_samples)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    args.output.write_text(result.model_dump_json(indent=2) + "\n")
    ranked = sum(o.rank is not None for o in result.operations)
    print(
        f"{len(result.reports)} reports, {result.duplicates_ignored} duplicates ignored, "
        f"{ranked}/{len(result.operations)} operations ranked"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
