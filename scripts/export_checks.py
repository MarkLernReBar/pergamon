"""Index the newest named sample per operation from published, offline receipts."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, TypeAdapter, model_validator

from pergamon.operation_checks import OperationCheck

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
INDEX = ROOT / "src/pergamon/data/operation_checks.json"


class Operation(BaseModel):
    provider: str
    capability: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.capability}"


class FullCheck(Operation):
    status: Literal["passed", "failed", "auth_blocked"]
    plan_and_compact: bool = False
    first_record_id: str | None = None
    primitives: int = 0
    source_urls: tuple[str, ...] = ()
    required_env: str | None = None


class FullReport(BaseModel):
    generated_at: AwareDatetime
    results: list[FullCheck]


class Receipt(Operation):
    fetched_at: AwareDatetime
    records: int = Field(gt=0)
    http: int = Field(ge=200, lt=300)
    url: str = Field(min_length=1)
    first_id_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Failure(Operation):
    failure: str = Field(min_length=1)


class Parks(Operation):
    fetched_at: AwareDatetime
    records: int = Field(gt=0)
    id: str = Field(min_length=1)
    source_urls: list[str] = Field(min_length=1)


class Example(Operation):
    fetched_at: AwareDatetime | None = None
    passed: bool
    records: int
    hosts: tuple[str, ...]
    body_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    error: str | None = None

    @model_validator(mode="after")
    def evidence(self) -> Self:
        if self.passed and not (
            self.records > 0
            and self.hosts
            and self.fetched_at
            and self.body_sha256
            and not self.error
        ):
            raise ValueError(f"Missing publisher evidence for {self.key}")
        return self


class MonitorRun(BaseModel):
    checked_at: AwareDatetime
    checks: list[Example]


class TrialInput(Operation, extra="forbid"):
    options: dict[str, JsonValue]
    mode: Literal["publisher", "snapshot"]


class Trial(TrialInput):
    version: str
    checked_at: AwareDatetime
    route: Literal["full", "compact"]
    total_ms: int = Field(ge=0)
    requests: int = Field(ge=0)
    passed: bool
    failure: str | None = Field(default=None, min_length=1)
    records: int | None = Field(default=None, gt=0)
    first_id_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    fetched_at: AwareDatetime | None = None
    url: str | None = Field(default=None, pattern="^https://")
    http: int | None = Field(default=None, ge=200, lt=300)

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        if (self.mode == "snapshot") != (self.provider == "edgar-snapshot"):
            raise ValueError("Incorrect source for the named operation")
        if self.mode == "snapshot" and self.requests:
            raise ValueError("Offline snapshot unexpectedly accessed a publisher")
        if self.passed:
            if not (self.records and self.first_id_sha256 and self.fetched_at and self.url):
                raise ValueError("Missing record evidence")
            if self.mode == "publisher" and not (self.http and self.requests):
                raise ValueError("Missing upstream response")
        if self.passed == bool(self.failure):
            raise ValueError("Outcome and failure disagree")
        return self


class Sample(Operation):
    checked_at: AwareDatetime
    status: Literal["passed", "failed", "blocked"]
    kind: Literal["publisher", "local", "snapshot"] = "publisher"


def sample(op: Operation, at: datetime, *, passed: bool = True, blocked: bool = False) -> Sample:
    return Sample(
        provider=op.provider,
        capability=op.capability,
        checked_at=at,
        status="blocked" if blocked else "passed" if passed else "failed",
        kind="snapshot"
        if op.provider == "edgar-snapshot"
        else ("local" if op.key == "feeds:feeds.list" else "publisher"),
    )


def historical(path: Path) -> Iterator[Sample]:
    report = FullReport.model_validate_json(path.read_bytes())
    for row in report.results:
        if row.key in {"crossref:cache.probe", "gateway:batch.probe", "mcp:stdio"}:
            continue
        if row.status == "passed" and not (
            row.primitives > 0
            and row.first_record_id
            and row.plan_and_compact
            and (row.source_urls or row.key == "feeds:feeds.list")
        ):
            raise ValueError(f"Missing record evidence for {row.key}")
        if row.status == "auth_blocked" and not row.required_env:
            raise ValueError(f"Missing setup requirement for {row.key}")
        yield sample(
            row,
            report.generated_at,
            passed=row.status == "passed",
            blocked=row.status == "auth_blocked",
        )


def parity(path: Path) -> Iterator[Sample]:
    # Early failures have no timestamp on the row. Their file names contain the UTC run start.
    parser = TypeAdapter(Failure | Receipt)
    with path.open() as stream:
        for line in stream:
            row = parser.validate_json(line)
            if isinstance(row, Failure):
                stamp = path.stem.rsplit("-", 1)[1]
                start = datetime.strptime(stamp, "%Y%m%dT%H%M%S%f").replace(tzinfo=UTC)
                yield sample(row, start, passed=False)
            else:
                yield sample(row, row.fetched_at)


def checks(docs: Path) -> Iterator[tuple[Path, Sample]]:
    for name in ("live-verification.json", "source-expansion.json"):
        path = docs / name
        for row in historical(path):
            yield path, row
    for path in sorted([*docs.glob("*-checks.jsonl"), *(docs / "verification").glob("*.jsonl")]):
        for row in parity(path):
            yield path, row
    path = docs / "parks-checks.json"
    for park in TypeAdapter(list[Parks]).validate_json(path.read_bytes()):
        yield path, sample(park, park.fetched_at)
    examples = TypeAdapter(list[Example])
    for name in ("0.4/new-operations", "0.5/library", "0.6/operations"):
        path = docs / f"benchmarks/{name}.json"
        for case in examples.validate_json(path.read_bytes()):
            if not case.fetched_at:
                raise ValueError(f"Missing date for {case.key}")
            yield path, sample(case, case.fetched_at, passed=case.passed)
    # This historical report only recorded local 503s. Its dated release note
    # identifies the missing SEC contact and confirms no publisher request.
    path = docs / "benchmarks/0.5/sec-unconfigured.json"
    for case in examples.validate_json(path.read_bytes()):
        if (
            case.provider != "sec"
            or case.passed
            or case.hosts
            or case.records
            or case.error != "HTTP 503"
        ):
            raise ValueError("Unexpected SEC configuration report")
        yield path, sample(case, datetime(2026, 12, 13, tzinfo=UTC), blocked=True)
    for path in [docs / "assets/checks.json", *sorted(docs.glob("benchmarks/*/checks/*.json"))]:
        run = MonitorRun.model_validate_json(path.read_bytes())
        for case in run.checks:
            yield path, sample(case, run.checked_at, passed=case.passed)
    for path in sorted(docs.glob("benchmarks/*/operation-trials.json")):
        for trial in TypeAdapter(list[Trial]).validate_json(path.read_bytes()):
            yield path, sample(trial, trial.checked_at, passed=trial.passed)


def latest(rows: Iterable[tuple[Path, Sample]], docs: Path = DOCS) -> dict[str, OperationCheck]:
    selected: dict[str, tuple[datetime, OperationCheck]] = {}
    for path, row in rows:
        observed = row.checked_at.astimezone(UTC)
        check = OperationCheck(
            status=row.status,
            kind=row.kind,
            checked_on=observed.date(),
            report=path.relative_to(docs).as_posix(),
        )
        previous = selected.get(row.key)
        if previous is None or observed > previous[0]:
            selected[row.key] = observed, check
        elif observed == previous[0] and check.status != previous[1].status:
            raise ValueError(f"Conflicting outcomes for {row.key} at {observed}")
    return {key: check for key, (_, check) in sorted(selected.items())}


def render(docs: Path = DOCS) -> bytes:
    index = latest(checks(docs), docs)
    return TypeAdapter(dict[str, OperationCheck]).dump_json(index, indent=2) + b"\n"


if __name__ == "__main__":
    INDEX.write_bytes(render())
