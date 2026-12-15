"""Render portable requests and evidence deltas from saved research without publisher access."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from pergamon.questions import AskRequest, Changes, CitedTable, Coverage, Report, Row, Snapshot
from pergamon.research import SourceResult

ExportStatus = Literal["complete", "partial", "empty"]
ExportOperation = Literal["refresh", "fresh"]
ExportErrorCode = Literal[
    "missing_input",
    "invalid_json",
    "invalid_report",
    "snapshot_mismatch",
    "not_a_result",
    "no_rows",
    "no_comparison",
    "invalid_page",
]


class ExportError(BaseModel, extra="forbid"):
    """The typed refusal written to stderr; nothing is printed to stdout."""

    code: ExportErrorCode
    message: str


class ExportRecipe(BaseModel, extra="forbid"):
    """The strict next-run request, and whether that run is a comparison."""

    kind: Literal["recipe"] = "recipe"
    operation: ExportOperation
    request: AskRequest


class ExportChanges(BaseModel, extra="forbid"):
    """A saved comparison: the refreshed snapshot and the rows it added or changed."""

    kind: Literal["changes"] = "changes"
    operation: Literal["comparison"] = "comparison"
    question: str
    status: ExportStatus
    coverage: Coverage
    snapshot: Snapshot
    changes: Changes
    rows: list[Row]
    sources: list[SourceResult]


class ExportRejected(Exception):
    def __init__(self, code: ExportErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def result_status(report: CitedTable, operation: str) -> ExportStatus:
    if report.status == "complete":
        return "complete"
    if report.status == "partial":
        return "partial"
    if report.status == "empty":
        return "empty"
    raise ExportRejected(
        "not_a_result",
        f"A {report.status} report is not a result. Export replays complete, partial or "
        f"empty reports only, and will not silently turn {report.status} into {operation}.",
    )


def next_recipe(report: Report) -> ExportRecipe:
    """Repeat the saved question and limits, comparing only when a snapshot exists."""
    result_status(report, "a next run")
    if report.snapshot is None:
        operation: ExportOperation = "fresh"
        request = report.recipe.model_copy(
            update={"fresh": True, "preview": False, "previous": None}
        )
    else:
        operation = "refresh"
        request = report.recipe.model_copy(
            update={"fresh": True, "preview": False, "previous": report.snapshot}
        )
    strict = AskRequest.model_validate(request.model_dump())
    return ExportRecipe(operation=operation, request=strict)


def cited_rows(report: CitedTable, selected: list[Row]) -> tuple[list[Row], list[SourceResult]]:
    """Keep selected rows and only the sources they cite, renumbered to match."""
    order: dict[int, int] = {}
    for row in selected:
        cells = [*row.fields.values(), *(c for group in row.conflicts.values() for c in group)]
        for cell in cells:
            order.setdefault(cell.source, len(order))
    rows = [
        row.model_copy(
            update={
                "fields": {
                    name: cell.model_copy(update={"source": order[cell.source]})
                    for name, cell in row.fields.items()
                },
                "conflicts": {
                    name: [cell.model_copy(update={"source": order[cell.source]}) for cell in group]
                    for name, group in row.conflicts.items()
                },
            }
        )
        for row in selected
    ]
    sources = [report.sources[index] for index in sorted(order, key=order.__getitem__)]
    return rows, sources


def _check_changes(report: Report, snapshot: Snapshot, changes: Changes) -> None:
    """Reconcile a stored comparison with its snapshot; the baseline is not saved."""
    groups = {
        "added": changes.added,
        "changed": changes.changed,
        "removed": changes.removed,
        "unobserved": changes.unobserved,
    }
    if any(len(keys) != len(set(keys)) for keys in groups.values()):
        raise ExportRejected("invalid_report", "The saved comparison repeats a row identity.")
    if len({key for keys in groups.values() for key in keys}) != sum(
        len(keys) for keys in groups.values()
    ):
        raise ExportRejected("invalid_report", "The saved comparison lists a row in two states.")
    if changes.removed and not snapshot.exhaustive:
        raise ExportRejected(
            "invalid_report",
            "A bounded refresh cannot report removal; missing rows are unobserved.",
        )
    current = set(snapshot.entries)
    cited = set(changes.added) | set(changes.changed)
    if current != {row.key for row in report.rows}:
        raise ExportRejected(
            "invalid_report", "Saved snapshot and returned row identities disagree."
        )
    if current.intersection((*changes.removed, *changes.unobserved)):
        raise ExportRejected("invalid_report", "The comparison marks a current row missing.")
    if not cited <= current:
        raise ExportRejected(
            "invalid_report", "The comparison cites rows the snapshot does not hold."
        )
    if changes.unchanged != len(snapshot.entries) - len(cited):
        raise ExportRejected(
            "invalid_report", "The stored counts disagree with the saved snapshots."
        )


def export_changes(report: Report) -> ExportChanges:
    status = result_status(report, "a comparison")
    if report.snapshot is None or report.changes is None:
        raise ExportRejected(
            "no_comparison",
            "Changes need a saved refresh report with a recorded comparison and snapshot. "
            "This report was a first run; export csv replays it.",
        )
    _check_changes(report, report.snapshot, report.changes)
    keys = set(report.changes.added) | set(report.changes.changed)
    rows, sources = cited_rows(report, [row for row in report.rows if row.key in keys])
    # Reuse the Report contract so every remapped citation is verified against its record.
    checked = Report(
        status="partial" if rows else "empty",
        question=report.question,
        guidance=report.guidance,
        recipe=report.recipe,
        sources=sources,
        rows=rows,
        coverage=report.coverage,
        snapshot=report.snapshot,
        changes=report.changes,
    )
    return ExportChanges(
        question=checked.question,
        status=status,
        coverage=checked.coverage,
        snapshot=report.snapshot,
        changes=report.changes,
        rows=checked.rows,
        sources=checked.sources,
    )
