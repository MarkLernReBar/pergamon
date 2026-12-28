"""Local watch state for one recipe: exact, cited comparison between repeat runs.

The state lives in one private local file per recipe. The first run stores the full
report as the baseline; every later fresh run is compared against it. A failed read
never replaces stored evidence, and every write is atomic, so an interrupted run
leaves the previous baseline intact. Nothing here contacts the network beyond the
research run itself, and nothing leaves this machine.

A run in which a source answered in part adds its new and changed rows. What it left out stays as
it was, so a part that is down for long does not repeat the same change on every run.

A row that a bounded or partial run did not return stays in the state with its old citation, so its
return is not reported as new. Only a run that covers the whole scope can remove a row.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, JsonValue, ValidationError, model_validator

from pergamon.errors import InvalidOptions
from pergamon.private_files import write_private
from pergamon.questions import Changes, Digest, Fact, Row, Snapshot
from pergamon.research import Research
from pergamon.tables import difference, row_fingerprints
from pergamon.workflow_models import WorkflowReport, WorkflowRequest
from pergamon.workflows import run_workflow

_REQUEST_ID = "watch"
VERSION: Literal[1] = 1
# The most rows that a snapshot can hold.
_MOST_ROWS = 1_000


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
        description="True when source failures kept the stored baseline untouched. A source that "
        "answered in part can still add new or changed rows, and then this is false. Also true "
        "when another run stored its result while this one was reading. That result then stays.",
    )
    attempted_at: datetime | None = Field(
        default=None, description="When this run began. It says nothing about what was read."
    )
    confirmed_at: datetime | None = Field(
        default=None,
        description="When a run last read every source whole. A run with a failed or partly "
        "failed source never moves it, also when it stores new rows of the others. A baseline "
        "that began with a source missing has the newest whole read that it holds, or any read.",
    )
    baseline_partial: bool = Field(
        default=False,
        description="A source had failed when the compared baseline was stored, so an added row "
        "may be old.",
    )


class WatchState(BaseModel, extra="forbid"):
    version: Literal[1] = VERSION
    query_hash: Digest
    report: WorkflowReport
    confirmed_at: datetime | None = Field(
        default=None,
        description="Set when the stored rows are newer than the last run that read every source "
        "whole. Otherwise the report tells it.",
    )

    @model_validator(mode="before")
    @classmethod
    def _find_date(cls, state: Any) -> Any:
        """An earlier version refuses a new field here and ignores one in a source. So the file
        holds the date in its first source."""
        match state:
            case {"report": {"sources": [{"confirmed_at": found}, *_]}}:
                return {"confirmed_at": found, **state}
        return state

    def for_file(self) -> str:
        text = self.model_dump_json(exclude={"confirmed_at"})
        if self.confirmed_at is None:
            return text
        state = json.loads(text)
        state["report"]["sources"][0]["confirmed_at"] = self.confirmed_at.isoformat()
        return json.dumps(state, ensure_ascii=False)

    def confirmed(self) -> datetime | None:
        return self.confirmed_at or _confirmed_at(self.report)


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
    failures = []
    for source in report.sources:
        if source.error is not None:
            why = f"{source.error.code}: {source.error.message}"
        elif source.provenance is not None and source.provenance.failed_reads:
            why = "partial: some requests of this source failed. Its rows may be incomplete."
        else:
            continue
        failures.append(
            SourceFailure(
                provider=source.call.provider, capability=source.call.capability, error=why
            )
        )
    return failures


def _confirmed_at(report: WorkflowReport) -> datetime | None:
    read = [source.provenance for source in report.sources if source.provenance]
    whole = [one for one in read if not one.failed_reads]
    return max((one.fetched_at for one in whole or read), default=None)


def _with_unobserved(
    prior: WorkflowReport, current: WorkflowReport, unobserved: list[str], *, hole: bool = False
) -> WorkflowReport:
    """The new report plus the rows it could not check, each with its earlier citation.

    After a read with a ``hole``, the same goes for the fields that a row lost.
    """
    missing = set(unobserved)
    kept = [row for row in prior.rows if row.key in missing][: _MOST_ROWS - len(current.rows)]
    if not kept and not hole:
        return current
    sources = list(current.sources)
    places: dict[int, int] = {}
    rows = [row.model_copy(deep=True) for row in kept]

    def carry(row: Row) -> None:
        """Let the cells of an earlier row cite their source at its new place."""
        for cell in (*row.fields.values(), *(c for cells in row.conflicts.values() for c in cells)):
            if cell.source not in places:
                places[cell.source] = len(sources)
                sources.append(prior.sources[cell.source])
            cell.source = places[cell.source]

    for row in rows:
        carry(row)
    read = [row.model_copy(deep=True) for row in current.rows]
    if hole:
        earlier = {row.key: row for row in prior.rows}
        for row in read:
            before = earlier.get(row.key)
            if before is None or not before.fields.keys() - row.fields.keys():
                continue
            lost = before.model_copy(deep=True)
            carry(lost)
            row.gaps = {name: why for name, why in row.gaps.items() if name not in lost.fields}
            row.fields = lost.fields | row.fields
            row.links = lost.links | row.links
            row.conflicts = lost.conflicts | row.conflicts
    old, now = prior.coverage.possible_providers, current.coverage.possible_providers
    providers = None if old is None or now is None else sorted({*old, *now})
    merged = current.model_copy(
        update={
            "status": "partial",
            "sources": sources,
            "rows": [*read, *rows],
            "coverage": current.coverage.model_copy(
                update={"possible_providers": providers, "exhaustive": False}
            ),
        }
    )
    merged.snapshot = Snapshot(
        query_hash=current.recipe.query_hash(),
        entries=row_fingerprints(merged),
        exhaustive=False,
    )
    return merged.revalidated()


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


def _store(path: Path, prior: WatchState | None, state: WatchState) -> WatchState | None:
    """Write the state, unless another run stored one since ``prior`` was read. Then return that."""
    stored = _load_state(path, state.report.recipe)
    if stored is not None and stored != prior:
        return stored
    write_private(path, state.for_file())
    return None


async def watch_once(service: Research, recipe: WorkflowRequest, path: Path) -> WatchResult:
    """Run the recipe fresh, compare it to the stored baseline and keep the state current."""
    prior = await asyncio.to_thread(_load_state, path, recipe)
    request = recipe.model_copy(update={"preview": False, "fresh": True, "previous": None})
    attempted_at = datetime.now(UTC)
    report = await run_workflow(service, request, _REQUEST_ID)
    result = WatchResult(
        baseline=False,
        status=report.status,
        failures=_failures(report),
        attempted_at=attempted_at,
        confirmed_at=prior.confirmed() if prior else None,
        baseline_partial=bool(prior and _failures(prior.report)),
    )
    if report.status == "failed" or report.snapshot is None:
        # A failed read never replaces a known-good baseline.
        result.preserved = prior is not None
        return result
    if prior is not None:
        diff = compare_reports(prior.report, report)
        missing = sorted({*diff.changes.removed, *diff.changes.unobserved})
        # A source that did not answer at all can hold what the others are matched with, so such a
        # run stores nothing. One that answered in part adds what it did send.
        hole = bool(result.failures) and not any(source.error for source in report.sources)
        if hole:
            report = await asyncio.to_thread(
                _with_unobserved, prior.report, report, missing, hole=True
            )
            diff = compare_reports(prior.report, report)
            left_out = len(missing) - len(diff.changes.unobserved)
            diff.changes.unchanged -= left_out
            diff.changes.unobserved = missing
        result.changes, result.rows = diff.changes, diff.rows
        if result.failures and not (hole and diff.rows):
            result.preserved = True
            return result
        if not hole:
            report = await asyncio.to_thread(
                _with_unobserved, prior.report, report, diff.changes.unobserved
            )
    state = WatchState(query_hash=report.recipe.query_hash(), report=report)
    if prior is not None and result.failures:
        state.confirmed_at = result.confirmed_at
    if other := await asyncio.to_thread(_store, path, prior, state):
        # An older run must not undo a newer baseline. A change can so be told twice, never lost.
        result.preserved, result.confirmed_at = True, other.confirmed()
        return result
    result.baseline = prior is None
    result.confirmed_at = state.confirmed()
    return result
