"""One local plan → explicit run → offline answers contract for CLI, Python and MCP."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, JsonValue, StrictBool, model_validator

from pergamon.answers import AnswerPage, RowDetail, answer_csv, answers, detail
from pergamon.collection import next_request
from pergamon.errors import InvalidOptions
from pergamon.planning import PlanRequest, TaskPlan, build_plan
from pergamon.questions import Changes, RowKey
from pergamon.registry import ProviderRegistry
from pergamon.research import Limit, Query, Research
from pergamon.sessions import Handle, Session, SessionStore
from pergamon.workflow_models import WorkflowReport, WorkflowRequest, parse_workflow_request
from pergamon.workflows import run_workflow

Part = Literal["show", "detail", "csv", "report", "changes", "continue", "refresh"]


class Selection(BaseModel, extra="forbid"):
    part: Part = "show"
    key: RowKey | None = None
    page: int = Field(default=1, ge=1, strict=True)

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.part == "detail") != (self.key is not None):
            raise ValueError("Supply a row key only for detail.")
        if self.page != 1 and self.part != "show":
            raise ValueError("Use page with show to read saved answers.")
        return self


class AgentRequest(BaseModel, extra="forbid"):
    topic: Literal["agent", "session"] = "agent"
    query: Query
    inputs: dict[str, JsonValue] = Field(default_factory=dict)
    preview: StrictBool = True
    limit: Limit | None = None
    max_pages: int = Field(default=1, ge=1, strict=True)
    fresh: StrictBool = False

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.topic == "session":
            selection = Selection.model_validate(self.inputs)
            if self.limit is not None or self.fresh:
                raise ValueError(
                    "Saved sessions keep their original limit. Use refresh for fresh data."
                )
            if selection.part not in ("continue", "refresh") and self.max_pages != 1:
                raise ValueError("Offline reads use page. Only publisher reads use max_pages.")
        return self


class AgentReply(BaseModel, extra="forbid"):
    status: Literal[
        "complete",
        "partial",
        "empty",
        "failed",
        "preview",
        "clarify",
        "unavailable",
        "unsupported",
        "review",
    ]
    guidance: str
    session: Handle | None = None
    storage: Literal["memory", "directory"] | None = None
    publisher_pages: int | None = None
    evidence_rows: int | None = None
    result: AnswerPage | None = None
    plan: TaskPlan | None = None
    preview: WorkflowReport | None = None
    run: AgentRequest | None = None
    next_page: AgentRequest | None = None
    next_search: AgentRequest | None = None
    citation: AgentRequest | None = None
    export: AgentRequest | None = None
    refresh: AgentRequest | None = None
    changes: Changes | None = None
    detail: RowDetail | None = None
    csv: str | None = None
    report: WorkflowReport | None = None
    failure: WorkflowReport | None = None


def search_tasks(
    registry: ProviderRegistry, query: str, limit: int, *, capabilities_only: bool = False
) -> list[JsonValue]:
    """Keep provider hits in their original shape. Distinguish plans from capabilities."""
    limit = max(1, min(limit, 100))
    hits: list[JsonValue] = []
    if not capabilities_only and 0 < len(query.strip()) <= 300:
        plan = build_plan(registry, PlanRequest(task=query), enable_ask=False)
        if plan.workflow:
            hits.append(
                {
                    "kind": "workflow",
                    "plan": plan.model_dump(mode="json", exclude_none=True),
                    "preview": {"topic": "agent", "query": query},
                }
            )
    if len(hits) < limit:
        hits.extend(
            hit.model_dump(mode="json")
            for hit in registry.search_capabilities(query, limit=limit - len(hits))
        )
    return hits


def _planned(plan: TaskPlan, request: AgentRequest) -> WorkflowRequest | None:
    if plan.question_status not in ("ready", None):
        return None
    if plan.workflow and (action := plan.workflow.research):
        workflow = action.query
        inputs = action.inputs
    elif plan.calls and (plan.question_status == "ready" or plan.route == "identifier"):
        workflow = "monitor"
        inputs = {"calls": [c.model_dump(mode="json", exclude_none=True) for c in plan.calls]}
    else:
        return None
    return parse_workflow_request(
        {
            "workflow": workflow,
            "inputs": inputs,
            "limit": request.limit or (3 if workflow == "prospect" else 20),
            "preview": request.preview,
            "fresh": request.fresh,
        }
    )


async def _read(
    store: SessionStore, saved: Session, selection: Selection, failure: WorkflowReport | None = None
) -> AgentReply:
    report = saved.report()
    reply = AgentReply(
        status="partial" if failure else report.status,
        guidance=report.guidance,
        session=saved.id,
        storage="directory" if store.directory else "memory",
        publisher_pages=len(saved.pages),
        evidence_rows=len(report.rows),
        failure=failure,
    )
    if report.recipe.workflow == "company" and any("selection" in row.gaps for row in report.rows):
        reply.guidance = "Choose an LEI from the candidates before checking a parent."
    if failure:
        reply.guidance = (
            "Publisher read failed. Earlier pages are still available. " + failure.guidance
        )
    part = selection.part
    if part == "report":
        reply.report = report
    elif part == "detail" and selection.key is not None:
        reply.detail = detail(report, selection.key)
    elif part == "csv":
        reply.csv = answer_csv(report)
    elif part == "changes":
        if not saved.baseline:
            raise InvalidOptions("Refresh this session before asking for changes.")
        reply.changes = saved.changes_since(await store.load(saved.baseline))
    else:
        view = answers(report, selection.page)
        # Only the collected chain can authorize another window. Never reuse page one's cursor.
        view.next_search = None
        reply.result = view

        def follow(part: Part, *, budget: int = 1, **fields: JsonValue) -> AgentRequest:
            return AgentRequest(
                topic="session",
                query=saved.id,
                inputs={"part": part, **fields},
                max_pages=budget,
                preview=part not in ("continue", "refresh"),
            )

        if view.page < view.pages:
            reply.next_page = follow("show", page=view.page + 1)
        if next_request(saved.pages) is not None:
            reply.next_search = follow("continue")
        if view.rows:
            reply.citation = follow("detail", key=view.rows[0].key)
            reply.export = follow("csv")
        reply.refresh = follow("refresh", budget=len(saved.pages))
        if part in ("refresh", "continue") and saved.baseline:
            reply.changes = saved.changes_since(await store.load(saved.baseline))
    return reply


async def run_agent(service: Research, store: SessionStore, request: AgentRequest) -> AgentReply:
    """Default to a local preview, including when the next action would read another page."""
    prior = None
    plan = None
    selection = Selection()
    if request.topic == "session":
        prior = await store.load(request.query)
        selection = Selection.model_validate(request.inputs)
        if selection.part == "continue":
            following = next_request(prior.pages)
            if following is None:
                raise InvalidOptions("No verified publisher continuation. Read the saved coverage.")
            workflow = following.model_copy(update={"preview": request.preview})
        elif selection.part == "refresh":
            workflow = prior.pages[0].recipe.model_copy(
                update={"fresh": True, "previous": None, "preview": request.preview}
            )
        else:
            return await _read(store, prior, selection)
    else:
        plan = build_plan(
            service.registry,
            PlanRequest(task=request.query, inputs=request.inputs, as_question=True),
            enable_ask=False,
        )
        ready = _planned(plan, request)
        if ready is None:
            return AgentReply(
                status="review"
                if plan.question_status in (None, "ready")
                else plan.question_status,
                plan=plan,
                guidance=plan.guidance,
            )
        workflow = ready
    if request.preview:
        preview = await run_workflow(service, workflow, "preview")
        return AgentReply(
            status="preview",
            plan=plan,
            preview=preview,
            guidance="No publisher contacted. Check the scope and pass run to research.",
            run=request.model_copy(update={"preview": False}),
        )
    saved, failure = await store.collect(
        service, workflow, request.max_pages, prior=prior, refresh=selection.part == "refresh"
    )
    if saved is None:
        assert failure is not None
        return AgentReply(
            status="failed",
            guidance=failure.guidance,
            failure=failure,
            session=prior.id if prior else None,
        )
    return await _read(store, saved, selection, failure)
