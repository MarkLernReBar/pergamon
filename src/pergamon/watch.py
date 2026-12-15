"""Local watch state for one recipe: exact, cited comparison between repeat runs.

The state lives in one private local file per recipe. The first run stores the full
report as the baseline; every later fresh run is compared against it. A failed read
never replaces stored evidence, and every write is atomic, so an interrupted run
leaves the previous baseline intact. Nothing here contacts the network beyond the
research run itself, and nothing leaves this machine.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, ValidationError

from pergamon.errors import InvalidOptions
from pergamon.questions import Changes, Digest, Fact, Row
from pergamon.research import Research
from pergamon.tables import difference
from pergamon.workflow_models import WorkflowReport, WorkflowRequest
from pergamon.workflows import run_workflow

_REQUEST_ID = "watch"
VERSION: Literal[1] = 1


class CitedValue(BaseModel, extra="forbid"):
    """One field value together with the evidence that produced it."""

    value: JsonValue
    provider: str
    capability: str
    record_id: str
    path: str
    confidence: Literal["direct", "corroborated", "candidate"]
    source_urls: list[str]
    fetched_at: datetime


class FieldDiff(BaseModel, extra="forbid"):
    """Exact old and new values for one field. A side is absent for added or dropped fields."""

    field: str
    old: CitedValue | None = None
    new: CitedValue | None = None


class RowDiff(BaseModel, extra="forbid"):
    key: str
    change: Literal["added", "changed", "removed"]
    reason: list[str] = Field(
        description="Field names that are new or changed, or gaps, links or conflicts when "
        "only those row attributes moved."
    )
    fields: list[FieldDiff]


class ReportDiff(BaseModel, extra="forbid"):
    """Row-level changes plus exact field values, the pure comparison behind a watch run."""

    changes: Changes
    rows: list[RowDiff]


class SourceFailure(BaseModel, extra="forbid"):
    provider: str
    capability: str
    error: str


class WatchResult(BaseModel, extra="forbid"):
    """What one watch run observed, in the shape a CLI can map straight to an exit code."""

    baseline: bool = Field(description="This run stored the first baseline for the recipe.")
    status: Literal["complete", "partial", "failed", "empty"]
    changes: Changes | None = None
    rows: list[RowDiff] = Field(default_factory=list)
    failures: list[SourceFailure] = Field(default_factory=list)
    preserved: bool = Field(
        default=False,
        description="True when source failures kept the stored baseline untouched.",
    )


class WatchState(BaseModel, extra="forbid"):
    version: Literal[1] = VERSION
    query_hash: Digest
    report: WorkflowReport


def _same_fact(left: Fact, right: Fact) -> bool:
    """Match the snapshot fingerprint: the source index itself is not evidence."""
    return (left.record_id, left.path, left.value, left.confidence) == (
        right.record_id,
        right.path,
        right.value,
        right.confidence,
    )


def _cited(report: WorkflowReport, fact: Fact) -> CitedValue:
    source = report.sources[fact.source]
    provenance = source.provenance
    if provenance is None:
        raise InvalidOptions(
            f"The {source.call.provider} evidence for {fact.record_id} carries no provenance."
        )
    return CitedValue(
        value=fact.value,
        provider=source.call.provider,
        capability=source.call.capability,
        record_id=fact.record_id,
        path=fact.path,
        confidence=fact.confidence,
        source_urls=list(provenance.source_urls),
        fetched_at=provenance.fetched_at,
    )


def _field_diffs(
    old: Row | None, new: Row | None, prior: WorkflowReport, current: WorkflowReport
) -> tuple[list[FieldDiff], list[str]]:
    old_fields = old.fields if old else {}
    new_fields = new.fields if new else {}
    diffs: list[FieldDiff] = []
    reason: list[str] = []
    for name in sorted(set(old_fields) | set(new_fields)):
        was = old_fields.get(name)
        now = new_fields.get(name)
        if was is not None and now is not None and _same_fact(was, now):
            continue
        reason.append(name)
        diffs.append(
            FieldDiff(
                field=name,
                old=_cited(prior, was) if was else None,
                new=_cited(current, now) if now else None,
            )
        )
    if not reason and old and new:
        if old.gaps != new.gaps:
            reason.append("gaps")
        if old.links != new.links:
            reason.append("links")
        if old.conflicts != new.conflicts:
            reason.append("conflicts")
    return diffs, reason


def compare_reports(prior: WorkflowReport, current: WorkflowReport) -> ReportDiff:
    """Compare two full reports of one recipe without any service or state file."""
    if prior.snapshot is None or current.snapshot is None:
        raise InvalidOptions("Compare full reports that both carry a snapshot.")
    if prior.snapshot.query_hash != current.snapshot.query_hash:
        raise InvalidOptions("Watch comparison needs reports of the same recipe.")
    changes = difference(prior.snapshot, current.snapshot)
    prior_rows = {row.key: row for row in prior.rows}
    current_rows = {row.key: row for row in current.rows}
    rows: list[RowDiff] = []
    for key in changes.added:
        fields, reason = _field_diffs(None, current_rows[key], prior, current)
        rows.append(RowDiff(key=key, change="added", reason=reason, fields=fields))
    for key in changes.changed:
        fields, reason = _field_diffs(prior_rows[key], current_rows[key], prior, current)
        rows.append(RowDiff(key=key, change="changed", reason=reason, fields=fields))
    for key in changes.removed:
        fields, reason = _field_diffs(prior_rows[key], None, prior, current)
        rows.append(RowDiff(key=key, change="removed", reason=reason, fields=fields))
    return ReportDiff(changes=changes, rows=rows)


def _failures(report: WorkflowReport) -> list[SourceFailure]:
    return [
        SourceFailure(
            provider=source.call.provider,
            capability=source.call.capability,
            error=f"{source.error.code}: {source.error.message}",
        )
        for source in report.sources
        if source.error is not None
    ]


def _load_state(path: Path, recipe: WorkflowRequest) -> WatchState | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as error:
        raise InvalidOptions(f"Cannot read the watch state {path}: {error}") from error
    try:
        state = WatchState.model_validate_json(raw)
    except ValidationError as error:
        problem = error.errors(include_url=False, include_input=False)[0]
        raise InvalidOptions(f"Invalid watch state {path}: {problem['msg']}") from error
    if state.query_hash != state.report.recipe.query_hash():
        raise InvalidOptions("The stored report belongs to a different recipe.")
    if state.query_hash != recipe.query_hash():
        raise InvalidOptions(
            f"The watch state {path} belongs to a different recipe. "
            "Use a separate state file per recipe."
        )
    if state.report.snapshot is None:
        raise InvalidOptions(f"The watch state {path} holds no snapshot to compare against.")
    return state


def _save_state(path: Path, state: WatchState) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pergamon-watch-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(state.model_dump_json())
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


async def watch_once(service: Research, recipe: WorkflowRequest, path: Path) -> WatchResult:
    """Run the recipe fresh, compare it to the stored baseline and keep the state current."""
    prior = await asyncio.to_thread(_load_state, path, recipe)
    request = recipe.model_copy(update={"preview": False, "fresh": True, "previous": None})
    report = await run_workflow(service, request, _REQUEST_ID)
    failures = _failures(report)
    if report.status == "failed" or report.snapshot is None:
        # A failed read never replaces a known-good baseline.
        return WatchResult(
            baseline=False,
            preserved=prior is not None,
            status=report.status,
            failures=failures,
        )
    state = WatchState(query_hash=report.recipe.query_hash(), report=report)
    if prior is None:
        await asyncio.to_thread(_save_state, path, state)
        return WatchResult(baseline=True, status=report.status, failures=failures)
    diff = compare_reports(prior.report, report)
    if not failures:
        await asyncio.to_thread(_save_state, path, state)
    return WatchResult(
        baseline=False,
        preserved=bool(failures),
        status=report.status,
        changes=diff.changes,
        rows=diff.rows,
        failures=failures,
    )
