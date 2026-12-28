"""One local plan → explicit run → offline answers contract for CLI, Python and MCP."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, Field, JsonValue, StrictBool, model_validator

from pergamon.answers import AnswerPage, RowDetail, answers, detail
from pergamon.assessment import Assessment, assess, export_answers, export_table, focus
from pergamon.collection import next_request
from pergamon.errors import InvalidOptions
from pergamon.evidence_view import EvidenceView, project
from pergamon.objectives import WebRead
from pergamon.planning import PlanRequest, TaskPlan, build_plan
from pergamon.questions import Changes, RowKey
from pergamon.registry import ProviderRegistry
from pergamon.research import Limit, Query, Research
from pergamon.sessions import Handle, Session, SessionStore
from pergamon.web_evidence import WebObservation
from pergamon.workflow_models import WorkflowReport, WorkflowRequest, parse_workflow_request
from pergamon.workflows import run_workflow

Part = Literal[
    "show",
    "detail",
    "table",
    "csv",
    "report",
    "changes",
    "continue",
    "refresh",
    "evidence",
    "attach",
    "observations",
]


class Selection(BaseModel, extra="forbid"):
    part: Part = "show"
    key: RowKey | None = None
    person_name: Query | None = None
    record_id: Query | None = None
    fields: list[Query] | None = Field(default=None, min_length=1, max_length=50)
    observation: WebObservation | None = None
    page: int = Field(default=1, ge=1, strict=True)

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.part in ("detail", "evidence")) != (self.key is not None):
            raise ValueError("Supply a row key only for detail or evidence.")
        if (self.person_name or self.record_id or self.fields) and self.part != "evidence":
            raise ValueError("Use selectors only with evidence.")
        if (self.part == "attach") != (self.observation is not None):
            raise ValueError("Supply one observation with attach.")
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
    table: AgentRequest | None = None
    export: AgentRequest | None = None
    refresh: AgentRequest | None = None
    changes: Changes | None = None
    detail: RowDetail | None = None
    evidence: EvidenceView | None = None
    assessment: Assessment | None = None
    web_reader: WebRead | None = None
    observations: list[WebObservation] | None = None
    follow_up: AgentRequest | None = None
    csv: str | None = None
    report: WorkflowReport | None = None
    failure: WorkflowReport | None = None


def search_tasks(
    registry: ProviderRegistry, query: str, limit: int, *, capabilities_only: bool = False
) -> list[JsonValue]:
    """Keep provider hits in their original shape. Distinguish plans from capabilities.

    A fact that no source holds comes first as ``kind="not_covered"``, then the tools near it.
    """
    limit = max(1, min(limit, 100))
    hits: list[JsonValue] = []
    if gaps := registry.not_covered(query):
        hits.extend(gap.model_dump(mode="json", exclude_none=True) for gap in gaps)
    elif not capabilities_only and 0 < len(query.strip()) <= 300:
        plan = build_plan(registry, PlanRequest(task=query), enable_ask=False)
        if plan.workflow or plan.objective:
            hits.append(
                {
                    "kind": "workflow" if plan.workflow else "objective",
                    "plan": plan.model_dump(mode="json", exclude_none=True),
                    "preview": {"topic": "agent", "query": query},
                }
            )
            if plan.objective:
                return hits
    left = limit if gaps else limit - len(hits)
    if left > 0:
        hits.extend(
            hit.model_dump(mode="json") for hit in registry.search_capabilities(query, limit=left)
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


def _left_out(plan: TaskPlan | None) -> str:
    """The answer of a run does not show its plan, so its guidance keeps what the plan left out."""
    conditions = plan.left_out() if plan else []
    return f" Left out: {', and '.join(conditions)}." if conditions else ""


async def _read(
    store: SessionStore,
    saved: Session,
    selection: Selection,
    registry: ProviderRegistry,
    failure: WorkflowReport | None = None,
) -> AgentReply:
    storage: Literal["directory", "memory"] = "directory" if store.directory else "memory"
    goal = saved.objective
    if not saved.pages or selection.part == "observations":
        if selection.part not in ("show", "attach", "observations") or selection.page != 1:
            raise InvalidOptions("This session has no publisher table. Use show or attach.")
        if not goal:
            raise InvalidOptions("No objective in this session.")
        return AgentReply(
            status="review",
            session=saved.id,
            storage=storage,
            publisher_pages=len(saved.pages),
            assessment=assess(goal, saved.report() if saved.pages else None, saved.observations),
            observations=saved.observations if selection.part == "observations" else None,
            web_reader=WebRead(objective=goal),
            guidance=(
                "Review the supplied passages with part=observations. External evidence "
                "does not verify identity or mailbox ownership."
                if saved.observations
                else "No publisher contacted. Attach one original passage with part=attach, "
                "observation={url, observed_at, excerpt} and preview=false."
            ),
        )
    report = saved.report()
    reply = AgentReply(
        status="partial" if failure else report.status,
        guidance=report.guidance,
        session=saved.id,
        storage=storage,
        assessment=assess(goal, report, saved.observations) if goal else None,
        web_reader=WebRead(objective=goal)
        if goal and goal.kind in ("person", "position")
        else None,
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
    if part == "evidence" and selection.key is not None:
        # This view must not also carry other people from the original objective.
        reply.assessment = None
        reply.web_reader = None
        reply.evidence = project(
            report,
            selection.key,
            person_name=selection.person_name,
            record_id=selection.record_id,
            fields=selection.fields,
        )
        reply.citation = AgentRequest(
            topic="session",
            query=saved.id,
            inputs={"part": "detail", "key": selection.key},
        )
    elif part == "report":
        reply.report = report
    elif part == "detail" and selection.key is not None:
        reply.detail = detail(report, selection.key)
    elif part == "csv":
        reply.csv = export_answers(report, reply.assessment)
    elif part == "table":
        reply.csv = export_table(report, reply.assessment)
    elif part == "changes":
        if not saved.baseline:
            raise InvalidOptions("Refresh this session before asking for changes.")
        reply.changes = saved.changes_since(await store.load(saved.baseline))
    else:
        view = answers(report, selection.page, registry=registry)
        # Only the collected chain can authorize another window. Never reuse page one's cursor.
        view.next_search = None
        if goal:
            focus(view, report, goal)
        reply.result = view
        if goal and goal.kind == "notice":
            calls: list[JsonValue] = []
            for row in view.rows:
                for action in row.actions:
                    linked = action.inputs["calls"]
                    if not isinstance(linked, list):
                        continue
                    for call in linked:
                        if (
                            isinstance(call, dict)
                            and call.get("provider") == "contracts-finder"
                            and call.get("capability") == "notices.buyer_contacts"
                            and call not in calls
                        ):
                            calls.append(call)
            if calls:
                reply.follow_up = AgentRequest(query="workflow monitor", inputs={"calls": calls})
                reply.guidance = (
                    "Preview follow_up to read buyer contacts for the visible notices. "
                    "The notice list alone cannot answer the contact question."
                )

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
            if goal and goal.person_name:
                reply.citation = follow(
                    "evidence",
                    key=view.rows[0].key,
                    person_name=goal.person_name,
                    record_id=goal.record_id,
                )
            reply.table = follow("table")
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
        if selection.part == "attach":
            if not prior.objective or prior.objective.kind not in (
                "page",
                "person",
                "organization",
                "position",
            ):
                raise InvalidOptions("Start with a web or contact objective to attach a passage.")
            assert selection.observation is not None
            if prior.objective.url and prior.objective.url != selection.observation.url:
                raise InvalidOptions("The observation must cite the requested page URL.")
            if request.preview:
                return AgentReply(
                    status="preview",
                    session=prior.id,
                    guidance="Save one external passage in a new local session. No publisher read.",
                    run=request.model_copy(update={"preview": False}),
                )
            branch = await store.checkpoint(prior.objective, prior, selection.observation)
            return await _read(store, branch, selection, service.registry)
        if not prior.pages:
            return await _read(store, prior, selection, service.registry)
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
            return await _read(store, prior, selection, service.registry)
    else:
        plan = build_plan(
            service.registry,
            PlanRequest(task=request.query, inputs=request.inputs, as_question=True),
            enable_ask=False,
        )
        ready = _planned(plan, request)
        if ready is None:
            if plan.web_reader and plan.objective and not request.preview:
                question = await store.checkpoint(plan.objective)
                return await _read(store, question, selection, service.registry)
            return AgentReply(
                assessment=assess(plan.objective) if plan.objective else None,
                web_reader=plan.web_reader,
                run=request.model_copy(update={"preview": False}) if plan.web_reader else None,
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
            assessment=assess(plan.objective) if plan and plan.objective else None,
            guidance="No publisher contacted. Check the scope and pass run to research."
            + _left_out(plan),
            run=request.model_copy(update={"preview": False}),
        )
    saved, failure = await store.collect(
        service,
        workflow,
        request.max_pages,
        prior=prior,
        refresh=selection.part == "refresh",
        objective=plan.objective if plan else None,
    )
    if saved is None:
        assert failure is not None
        return AgentReply(
            status="failed",
            guidance=failure.guidance,
            failure=failure,
            assessment=assess(plan.objective) if plan and plan.objective else None,
            session=prior.id if prior else None,
        )
    reply = await _read(store, saved, selection, service.registry, failure)
    reply.guidance += _left_out(plan)
    return reply
