"""Read pages of the most recent research result without recontacting publishers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from math import ceil
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, JsonValue

from pergamon.brief import PAGE_SIZE, Resources, brief
from pergamon.errors import InvalidOptions
from pergamon.exports import ExportRejected
from pergamon.investigations import InvestigationReport
from pergamon.research import Evidence, RecordsRequest, ResearchRequest, SourceResult
from pergamon.tables import csv_lines
from pergamon.workflow_models import Erate, WorkflowReport


class EvidenceRead(BaseModel, extra="forbid"):
    part: Literal["page", "report", "recipe"] = "page"
    page: int = Field(default=1, ge=1)


@dataclass(frozen=True)
class Held:
    result: WorkflowReport | Evidence | InvestigationReport
    request: ResearchRequest | RecordsRequest | None = None
    token: str = field(default_factory=lambda: uuid4().hex)

    def recipe(self) -> dict[str, JsonValue]:
        if isinstance(self.result, InvestigationReport):
            return {
                "topic": "investigation",
                "query": "run",
                "fresh": True,
                "inputs": self.result.recipe.model_dump(mode="json", exclude_none=True),
            }
        if isinstance(self.result, WorkflowReport):
            recipe = self.result.refresh()
            return {
                "topic": "workflow",
                "query": recipe.workflow,
                "limit": recipe.limit,
                "inputs": recipe.inputs.model_dump(mode="json", exclude_none=True),
                "fresh": True,
                "previous": recipe.previous.model_dump() if recipe.previous else None,
            }
        if self.request is None:
            raise InvalidOptions("Missing original record request.")
        return self.request.model_dump(mode="json", exclude_none=True)

    def csv(self) -> str:
        if not isinstance(self.result, WorkflowReport) or not self.result.rows:
            raise InvalidOptions("Only workflow results with rows have a CSV.")
        return "".join(csv_lines(self.result))

    def read(self, selection: EvidenceRead) -> dict[str, JsonValue]:
        if selection.part == "report":
            return self.result.model_dump(mode="json", exclude_none=True)
        if selection.part == "recipe":
            return self.recipe()
        return self.page(selection.page)

    def page(self, number: int = 1) -> dict[str, JsonValue]:
        report = self.result
        if isinstance(report, InvestigationReport):
            if number != 1:
                raise InvalidOptions("Use part=report for the full investigation.")
            base = f"pergamon://evidence/{self.token}"
            data = report.model_dump(mode="json", exclude={"recipe", "reports", "documents"})
            data.update(
                kind="brief",
                token=self.token,
                resources=Resources(
                    report=f"{base}/report.json", recipe=f"{base}/recipe.json"
                ).model_dump(exclude_none=True),
                steps={
                    name: {
                        "rows": len(step.rows),
                        "status": step.status,
                        "scope": step.coverage.scope,
                        "gaps": {row.key: row.gaps for row in step.rows if row.gaps},
                        "sources": [
                            s.provenance.model_dump(mode="json", exclude_none=True)
                            for s in step.sources
                            if s.provenance and report.links
                        ],
                        "limitations": step.coverage.limitations,
                    }
                    for name, step in report.reports.items()
                },
                documents=[
                    {
                        "row": doc.row,
                        "step": doc.step,
                        "status": doc.document.status if doc.document else "failed",
                        "proposal_dates": [day.isoformat() for day in doc.proposal_dates],
                        "citations": [
                            c.model_dump(mode="json", exclude_none=True)
                            for c in doc.document.matches
                        ]
                        if doc.document
                        else [],
                    }
                    for doc in report.documents
                ],
                full={"topic": "evidence", "query": self.token, "inputs": {"part": "report"}},
            )
            return data
        if isinstance(report, WorkflowReport):
            try:
                page = brief(report, number, token=self.token)
            except ExportRejected as error:
                raise InvalidOptions(error.message) from error
            data = page.model_dump(mode="json", exclude_none=True)
            pages = page.pages
            recipe = report.recipe
            if isinstance(recipe, Erate):
                total = report.coverage.total
                current = recipe.inputs.page
                if total is not None and current * recipe.limit < total and current < 10_000:
                    data["next_search"] = {
                        "topic": "workflow",
                        "query": recipe.workflow,
                        "view": "brief",
                        "inputs": {**recipe.inputs.model_dump(mode="json"), "page": current + 1},
                        "limit": recipe.limit,
                        "fresh": recipe.fresh,
                    }
            else:
                data["next_calls"] = [
                    s.next_call.model_dump(mode="json", exclude_none=True)
                    for s in report.sources
                    if s.next_call
                ]
        else:
            pages = max(1, ceil(report.record_count / PAGE_SIZE))
            if not 1 <= number <= pages:
                raise InvalidOptions(f"Page must be between 1 and {pages}.")
            start = (number - 1) * PAGE_SIZE
            stop = start + PAGE_SIZE
            offset = 0
            sources: list[SourceResult] = []
            for source in report.sources:
                records = source.records[max(0, start - offset) : max(0, stop - offset)]
                if records or source.error or not source.records:
                    sources.append(source.model_copy(update={"records": records}))
                offset += len(source.records)
            data = report.model_copy(update={"sources": sources}).model_dump(
                mode="json", exclude_none=True
            )
            base = f"pergamon://evidence/{self.token}"
            refs = Resources(
                report=f"{base}/report.json",
                recipe=f"{base}/recipe.json",
                next=f"{base}/pages/{number + 1}" if number < pages else None,
            )
            data.update(
                kind="brief", page=number, pages=pages, resources=refs.model_dump(exclude_none=True)
            )
        data["token"] = self.token
        if number < pages:
            data["next_page"] = {
                "topic": "evidence",
                "query": self.token,
                "inputs": {"page": number + 1},
            }
        return data

    def resource(self, selection: EvidenceRead) -> str:
        return json.dumps(self.read(selection), ensure_ascii=False, separators=(",", ":"))
