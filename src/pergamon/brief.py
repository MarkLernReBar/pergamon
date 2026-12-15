"""Small pages of cited evidence from a held report. No publisher reads."""

from __future__ import annotations

from math import ceil
from typing import Literal

from pydantic import BaseModel

from pergamon.contracts import ErrorDetail, SourceProvenance
from pergamon.exports import ExportRejected, ExportStatus, cited_rows, result_status
from pergamon.questions import Changes, Coverage, Report, Row
from pergamon.workflow_models import WorkflowReport

PAGE_SIZE = 5


class Resources(BaseModel, extra="forbid"):
    report: str
    recipe: str
    csv: str | None = None
    next: str | None = None
    expires: str = "Read before the next successful brief in this MCP session or disconnect."


class Citation(BaseModel, extra="forbid"):
    provider: str
    capability: str
    provenance: SourceProvenance


class Failure(BaseModel, extra="forbid"):
    provider: str
    capability: str
    error: ErrorDetail


class Brief(BaseModel, extra="forbid"):
    kind: Literal["brief"] = "brief"
    status: ExportStatus
    question: str
    guidance: str
    coverage: Coverage
    changes: Changes | None = None
    row_count: int
    rows_with_conflicts: int
    page: int
    pages: int
    order: str = "Confirmed links first, then disagreements, then remaining rows in report order."
    rows: list[Row]
    sources: list[Citation]
    source_calls: int
    failures: list[Failure]
    resources: Resources | None = None


def _priority(row: Row) -> int:
    if any(link.status == "match" for link in row.links.values()):
        return 0
    return 1 if row.conflicts else 2


def brief(
    report: Report | WorkflowReport, page: int = 1, *, token: str | None = None
) -> Brief:
    """Retain exact facts and page-local citations without copying all publisher records."""
    status = result_status(report, "a brief")
    pages = max(1, ceil(len(report.rows) / PAGE_SIZE))
    if not 1 <= page <= pages:
        raise ExportRejected("invalid_page", f"Page must be between 1 and {pages}.")
    ordered = sorted(report.rows, key=_priority)
    rows, cited = cited_rows(report, ordered[(page - 1) * PAGE_SIZE : page * PAGE_SIZE])
    sources = []
    for source in cited:
        if source.provenance is None:
            raise ExportRejected("invalid_report", "A citation is missing its provenance.")
        sources.append(
            Citation(
                provider=source.call.provider,
                capability=source.call.capability,
                provenance=source.provenance,
            )
        )
    resources = None
    if token:
        namespace = "reports" if isinstance(report, Report) else "evidence"
        base = f"pergamon://{namespace}/{token}"
        resources = Resources(
            report=f"{base}/report.json",
            recipe=f"{base}/recipe.json",
            csv=f"{base}/table.csv" if report.rows else None,
            next=f"{base}/pages/{page + 1}" if page < pages else None,
        )
    return Brief(
        question=report.question if isinstance(report, Report) else report.recipe.workflow,
        status=status,
        guidance=report.guidance,
        coverage=report.coverage,
        changes=report.changes,
        row_count=len(report.rows),
        rows_with_conflicts=sum(bool(row.conflicts) for row in report.rows),
        page=page,
        pages=pages,
        rows=rows,
        sources=sources,
        source_calls=len(report.sources),
        failures=[
            Failure(provider=s.call.provider, capability=s.call.capability, error=s.error)
            for s in report.sources
            if s.error is not None
        ],
        resources=resources,
    )
