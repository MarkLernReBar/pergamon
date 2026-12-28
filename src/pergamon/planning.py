"""Local discovery, identifier resolution and validation. No outbound requests."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, ValidationError

from pergamon.alternatives import Alternative, alternative_name, requested_alternative
from pergamon.conditions import not_applied
from pergamon.contracts import NotCoveredMatch
from pergamon.errors import InvalidOptions, PergamonError, ProviderNotConfigured
from pergamon.handoff import (
    _ALTERNATIVES_SKILL,
    _PROVIDER_SKILLS,
    Handoff,
    for_calls,
    for_workflow,
    keep_objective,
)
from pergamon.objectives import Objective, WebRead, buyer_options, objective_for, page_objective
from pergamon.providers.portals import publishers
from pergamon.registry import ProviderRegistry
from pergamon.research import (
    Limit,
    Query,
    RecordCall,
    ResearchRequest,
    canonical_doi,
    plan,
    validate_call,
)
from pergamon.workflow_plans import LEFT_OUT, WorkflowPlan, propose, workflow_intent


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: Query
    inputs: dict[str, JsonValue] = Field(default_factory=dict)
    candidates: Limit = Field(default=1, description="Ranked alternatives for a text task")
    as_question: StrictBool = Field(
        default=False, description="Interpret a question locally for this plan only."
    )


class Candidate(BaseModel):
    provider: str
    capability: str
    summary: str
    status: Literal["ready", "needs_input", "unavailable"]
    required: list[str] = Field(default_factory=list)
    accepted: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    input_schema: dict[str, JsonValue] | None = None


QuestionStatus = Literal["ready", "clarify", "unsupported", "unavailable", "review"]


class TaskPlan(BaseModel):
    route: Literal["identifier", "discovery", "unmatched", "alternative", "workflow"]
    objective: Objective | None = None
    web_reader: WebRead | None = None
    workflow: WorkflowPlan | None = None
    question_status: QuestionStatus | None = Field(
        default=None, description="Local decision when question interpretation is enabled."
    )
    alternative: Alternative | None = None
    candidates: list[Candidate]
    calls: list[RecordCall]
    guidance: str
    handoff: Handoff | None = Field(
        default=None,
        description=(
            "Offline next action in the caller's language, with the installed guide. "
            "Absent for unmatched plans and never executable with missing inputs."
        ),
    )

    def left_out(self) -> list[str]:
        """The conditions of the question that the plan names and does not apply."""
        read = {(call.provider, call.capability) for call in self.calls}
        holders = [self.workflow] if self.workflow else [
            one for one in self.candidates if (one.provider, one.capability) in read
        ]
        named = [one for holder in holders for one in holder.problems if one.startswith(LEFT_OUT)]
        return list(dict.fromkeys(named))


def _with_handoff(plan: TaskPlan) -> TaskPlan:
    """Attach the offline next action. Unmatched plans stay guidance-only."""
    if plan.route == "unmatched":
        return plan
    if plan.workflow is not None:
        plan.handoff = for_workflow(plan.workflow)
    else:
        provider = next((call.provider for call in plan.calls), None) or next(
            (candidate.provider for candidate in plan.candidates), None
        )
        skill: str | None = None
        if plan.route == "alternative":
            skill = _ALTERNATIVES_SKILL
        elif provider is not None:
            skill = _PROVIDER_SKILLS.get(provider)
        plan.handoff = for_calls(plan.calls, skill=skill)
    return plan


def _no_source(gap: NotCoveredMatch) -> str:
    near = f" Near it: {', '.join(gap.instead)}. {gap.help}" if gap.instead else ""
    return f"No source here holds this fact ({gap.fact}). Who has it: {gap.source}.{near}"


def build_plan(
    registry: ProviderRegistry, request: PlanRequest, *, enable_ask: bool
) -> TaskPlan:
    original = request
    try:
        goal, inputs = objective_for(request.task, request.inputs)
    except InvalidOptions as exc:
        return TaskPlan(
            route="unmatched", question_status="clarify", calls=[], candidates=[],
            guidance=exc.message,
        )
    except ValidationError as exc:
        return TaskPlan(
            route="unmatched", question_status="clarify", calls=[], candidates=[],
            guidance="Check the requested subject and fields. " + ". ".join(
                ".".join(map(str, error["loc"])) + " " + error["msg"] for error in exc.errors()
            ),
        )
    if (options := buyer_options(request.task, inputs)) is not None:
        call = RecordCall(provider="contracts-finder", capability="notices.search", options=options)
        candidate = _check(registry, call)
        ready = candidate.status == "ready"
        result = _with_handoff(TaskPlan(
            route="discovery", candidates=[candidate], calls=[call] if ready else [],
            objective=goal, question_status="ready" if ready else "clarify",
            guidance=(
                "Search UK Contracts Finder. Preview the returned actions for buyer contacts. "
                "Each address is scoped to the organization and notice."
                if ready else "Check the Contracts Finder keyword, size and status."
            ),
        ))
        if ready and result.handoff:
            keep_objective(result.handoff, request.task, request.inputs)
        return result
    if goal and goal.kind in ("person", "organization", "position"):
        if goal.role and goal.role.casefold() == "superintendent" and not (
            goal.location or goal.domain or goal.url
        ):
            return TaskPlan(
                route="unmatched", question_status="clarify", objective=goal,
                calls=[], candidates=[],
                guidance="Which district? Supply its city and state in location or its domain.",
            )
        if (goal.url or not (goal.company and goal.location)
                or goal.role and goal.role.casefold() == "superintendent"):
            external = _external(goal)
            if "condition" in inputs:
                external.guidance += open_conditions([str(inputs["condition"])])
            return external
        hints: dict[str, JsonValue] = {"query": goal.company, "location": goal.location}
        if goal.domain:
            hints["website"] = goal.domain
        if any(k in inputs and inputs[k] != v for k, v in hints.items()) or (
            inputs.get("mode", "company") != "company"
        ):
            return TaskPlan(
                route="unmatched", question_status="clarify", objective=goal,
                calls=[], candidates=[], guidance="Resolve the conflicting company inputs.",
            )
        request = request.model_copy(
            update={"task": "workflow prospect", "inputs": {**inputs, **hints}}
        )
    elif goal and goal.kind == "page":
        return _external(goal)
    elif goal:
        request = request.model_copy(update={"inputs": inputs})
    result = _route(registry, request, enable_ask=enable_ask)
    if result.route == "unmatched" and not request.inputs and not goal:
        if page := page_objective(request.task):
            return _external(page)
    if result.workflow and result.workflow.research and result.workflow.name == "monitor":
        calls = result.workflow.research.inputs["calls"]
        if not goal and isinstance(calls, list) and calls and all(
            isinstance(c, dict) and c.get("provider") == "contracts-finder"
            and c.get("capability") == "notices.buyer_contacts" for c in calls
        ):
            goal = Objective(kind="notice", fields=["contact_email"])
    result.objective = goal
    if goal and result.handoff and result.question_status in ("ready", None):
        keep_objective(result.handoff, original.task, original.inputs)
        result.guidance = "Preview with handoff.mcp or handoff.cli_argv to keep the objective."
        if left_out := result.left_out():
            result.guidance = _left_out(left_out) + result.guidance
    return result


def open_conditions(conditions: list[str], candidates: Sequence[Candidate] = ()) -> str:
    """Name the limits that no call applies, on each candidate and in the text for guidance."""
    if not conditions:
        return ""
    for candidate in candidates:
        candidate.problems += [f"{LEFT_OUT}'{o}', which no option here holds" for o in conditions]
    named = "', '".join(conditions)
    return (
        f" Not applied: '{named}'. Set it as an option if the source has one, or check it in the "
        "records."
    )


def _left_out(conditions: list[str]) -> str:
    return (
        f"This plan leaves out {', and '.join(conditions)}. Check that in a source that holds the "
        "fact. "
    )


def _external(goal: Objective) -> TaskPlan:
    return TaskPlan(
        route="unmatched", question_status="review", calls=[], candidates=[], objective=goal,
        web_reader=WebRead(objective=goal),
        guidance=(
            "Use an authorized web reader for the original publication. Pergamon will not "
            "fetch the page. Run to save the question locally, then attach a cited passage."
            + (" For a directory search supply company and location (US city and state)."
               if goal.kind in ("organization", "person") and not goal.url else "")
        ),
    )


def _route(
    registry: ProviderRegistry, request: PlanRequest, *, enable_ask: bool
) -> TaskPlan:
    links = re.findall(r"https://[^\s]+", request.task)
    board = _reference(links[0].rstrip(".,?")) if len(links) == 1 else []
    # A local list is never a company category or a publisher search location.
    if not links and not request.inputs and re.search(r"\bcsv\b", request.task, re.I):
        if re.search(r"\b(?:watch|compare|change[ds]?)\b", request.task, re.I):
            return TaskPlan(
                route="unmatched", question_status="clarify", calls=[], candidates=[],
                guidance=(
                    "Open /ask/watch.html after pergamon serve --ask. Load the CSV locally, "
                    "review its targets, and compare with a saved baseline. For a single "
                    "workflow use pergamon watch RECIPE.json --state FILE."
                ),
            )
        if re.search(
            r"\b(?:enrich|prospects?|contacts?|businesses|companies)\b", request.task, re.I
        ):
            return TaskPlan(
                route="unmatched", question_status="clarify", calls=[], candidates=[],
                guidance=(
                    "Use pergamon prospects FILE locally to preview a license export or a CSV "
                    "with name and location. Review the rows before using --run --csv NEW_FILE."
                ),
            )
    if intent := workflow_intent(request.task, request.inputs, board):
        name, fields = intent
        proposal = propose(
            registry, name, fields,
            need_phrase=name == "hiring" and not request.task.lower().startswith("workflow"),
            question="" if request.task.lower().startswith("workflow") else request.task,
        )
        if proposal:
            left_out = [one for one in proposal.problems if one.startswith(LEFT_OUT)]
            details = [*proposal.required, *(p for p in proposal.problems if p not in left_out)]
            if proposal.research:
                guidance = (
                    "Pass workflow.research to research for a local preview. "
                    "Set preview=false to run after checking the inputs and sources."
                )
            else:
                guidance = "Resolve " + ", ".join(details) + " and plan again with inputs."
                if left_out and not details:
                    guidance = (
                        f"The business directories cannot check '{fields['condition']}'. Ask for "
                        "the place alone, or search for a source that holds that fact."
                    )
                if name == "hiring" and "board" in proposal.required:
                    guidance += " Name the employer's own board or paste its board URL."
                elif (
                    name == "erate"
                    and "state" in fields
                    and "state" not in request.inputs
                    and "state" not in proposal.required
                ):
                    guidance = f"State {fields['state']} is set. " + guidance
            if left_out and (proposal.research or details):
                guidance = _left_out(left_out) + guidance
            return _with_handoff(
                TaskPlan(
                    route="workflow", workflow=proposal, question_status=proposal.status,
                    calls=[], candidates=[], guidance=guidance,
                )
            )
        return TaskPlan(
            route="unmatched", question_status="unsupported", calls=[], candidates=[],
            guidance="Choose a workflow from pergamon://workflows or GET /v1/workflows.",
        )
    if not request.inputs and not links:
        award = re.fullmatch(
            r"(?:who received|who won|find|look up)\s+(?:(?:the|federal|[A-Z]{2,})\s+)?"
            r"(?:award|contract)\s+(?:number\s+|#)?([A-Z0-9-]*[0-9][A-Z0-9-]{4,})[?.]?",
            request.task, re.I,
        )
        if award and re.search(r"[A-Za-z]", award[1]):
            search = RecordCall(
                provider="usaspending", capability="awards.search",
                options={"query": award[1].upper(), "limit": 3},
            )
            candidate = _check(registry, search)
            ready = candidate.status == "ready"
            return _with_handoff(TaskPlan(
                route="discovery", candidates=[candidate], calls=[search] if ready else [],
                question_status="ready" if ready else "unavailable",
                guidance=(
                    "Search US federal awards. Verify the exact award ID and agency before "
                    "following the generated detail ID to cite the recipient."
                ),
            ))
        if re.match(
            r"how many (?:people work at|employees (?:work at|does))\b", request.task, re.I
        ):
            return TaskPlan(
                route="unmatched", question_status="unsupported", calls=[], candidates=[],
                guidance=(
                    "Current headcount needs a dated employer disclosure. For a public issuer "
                    "supply a CIK and filing source to workflow company. Job openings and "
                    "individual profiles cannot establish headcount."
                ),
            )
    if enable_ask or request.as_question:
        from pergamon.intent import plan_question

        return _with_handoff(plan_question(registry, request))
    return _with_handoff(prepare(registry, request))


# Match the entire input. URLs are recognized locally, never fetched or forwarded.
_IDENTIFIERS = (
    (
        r"(?:pmid:\s*|https://pubmed\.ncbi\.nlm\.nih\.gov/)(\d{1,9})/?",
        "pubmed",
        "articles.get",
        "pmid",
    ),
    (
        r"(?:https://clinicaltrials\.gov/study/)?(NCT\d{8})/?",
        "clinicaltrials",
        "studies.get",
        "nct_id",
    ),
    (
        r"(?:orcid:\s*|https://orcid\.org/)?(\d{4}-\d{4}-\d{4}-\d{3}[0-9X])/?",
        "orcid",
        "people.get",
        "orcid",
    ),
    (
        r"(?:wikidata:\s*|https://www\.wikidata\.org/wiki/)?(Q[1-9]\d*)/?",
        "wikidata",
        "entities.get",
        "id",
    ),
    (
        r"(?:lei:\s*|https://search\.gleif\.org/#/record/)?([A-Z0-9]{18}\d{2})/?",
        "gleif",
        "lei-records.get",
        "lei",
    ),
    (r"siren:\s*(\d{9})", "fr-recherche-entreprises", "companies.get", "siren"),
    (r"orgnr:\s*(\d{9})", "brreg-enhetsregisteret", "companies.get", "organisation_number"),
    (r"ein:\s*(\d{2}-?\d{7})", "propublica-nonprofits", "organizations.get", "ein"),
    (r"(?:ror:\s*|https://ror\.org/)(0[a-z0-9]{8})/?", "ror", "organizations.get", "ror_id"),
    (r"(?:https://openlibrary\.org/works/)?(OL\d{1,12}W)/?", "openlibrary", "works.get", "work_id"),
    (r"(?:https://openalex\.org/)?(W\d{1,15})/?", "openalex", "works.get", "id"),
    (r"cik:\s*(\d{1,10})", "sec", "companies.get", "identifier"),
)


_RECORD_LINKS = (
    (
        r"musicbrainz[.]org/release/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
        "musicbrainz", "releases.get", "mbid",
    ),
    (r"pypi[.]org/project/([A-Za-z0-9][A-Za-z0-9._-]*)", "pypi", "packages.get", "project"),
    (r"crates[.]io/crates/([A-Za-z0-9_-]+)", "crates", "crates.get", "crate"),
    (r"www[.]npmjs[.]com/package/([a-z0-9][a-z0-9._-]*)", "npmjs", "packages.get", "package"),
    (r"jobs[.]lever[.]co/([a-z0-9-]+)", "lever", "postings.list", "site"),
    (r"jobs[.]ashbyhq[.]com/([A-Za-z0-9_-]+)", "ashby", "board.get", "board_name"),
    (r"apply[.]workable[.]com/([a-z0-9-]+)", "workable", "jobs.list", "account"),
    (
        r"www[.]usaspending[.]gov/award/([A-Za-z0-9_-]+)",
        "usaspending", "awards.get", "award_id",
    ),
)


def _portal_record(task: str) -> RecordCall | None:
    for pub in publishers():
        if not pub.sample or not task.startswith(pub.base + "/"):
            continue
        if pub.platform == "socrata":
            pattern = r"/resource/([a-z0-9]{4}-[a-z0-9]{4})[.]json"
        elif pub.platform == "opendatasoft":
            pattern = r"/(?:api/explore/v2[.]1/catalog/datasets/([a-zA-Z0-9_-]+)/records)"
        else:
            continue
        if match := re.fullmatch(pattern, task[len(pub.base):]):
            return RecordCall(
                provider=pub.id, capability="records.query", options={"dataset_id": match[1]}
            )
    return None


def _reference(task: str) -> list[RecordCall]:
    if citation := re.fullmatch(
        r"([1-9]\d{0,2})\s+U\.?\s*S\.?\s+([1-9]\d{0,3})", task, re.I | re.ASCII
    ):
        return [
            RecordCall(
                provider="us-reports", capability="cases.search",
                options={"volume": int(citation[1]), "first_page": int(citation[2])},
            )
        ]
    if doi := canonical_doi(task):
        return plan(ResearchRequest(topic="papers", query=doi)).calls
    if task.startswith("https://"):
        for pattern, provider, cap, field in _RECORD_LINKS:
            if found := re.fullmatch(pattern + "/?", task.removeprefix("https://")):
                return [RecordCall(provider=provider, capability=cap, options={field: found[1]})]
        if record := _portal_record(task):
            return [record]
    for regex, provider, cap, field in _IDENTIFIERS:
        if found := re.fullmatch(regex, task, re.I | re.ASCII):
            value = found[1].lower() if field == "ror_id" else found[1].upper()
            if field == "ein":
                value = value.replace("-", "")
            return [RecordCall(provider=provider, capability=cap, options={field: value})]
    if artwork := re.fullmatch(
        r"(?:(?:artic|art institute of chicago)\s*:?\s*(?:artwork\s*)?"
        r"(?:(?:object|id|number)\s*)?#?|https://www\.artic\.edu/artworks/)"
        r"(\d{1,10})(?:/[a-zA-Z0-9-]*)?",
        task,
        re.I | re.ASCII,
    ):
        return [
            RecordCall(
                provider="artic",
                capability="artworks.get",
                options={"artwork_id": int(artwork[1])},
            )
        ]
    if repo := re.fullmatch(r"https://github\.com/([\w-]+)/([\w.-]+)/?", task, re.ASCII | re.I):
        if repo[2] not in {".", ".."}:
            return [
                RecordCall(
                    provider="github",
                    capability="repos.get",
                    options={"owner": repo[1], "repo": repo[2]},
                )
            ]
    board = re.fullmatch(
        r"https://(?:job-)?boards\.greenhouse\.io/([a-z0-9-]+)(?:/jobs/(\d+))?/?", task
    )
    if board:
        options: dict[str, JsonValue] = {"board_token": board[1]}
        if board[2]:
            options["job_id"] = int(board[2])
        return [
            RecordCall(
                provider="greenhouse",
                capability="jobs.get" if board[2] else "jobs.list",
                options=options,
            )
        ]
    return []


def _check(registry: ProviderRegistry, call: RecordCall) -> Candidate:
    adapter, cap = registry.capability(call.provider, call.capability)
    candidate = Candidate(
        provider=call.provider, capability=call.capability, summary=cap.summary, status="ready"
    )
    try:
        validate_call(registry, call)
    except ProviderNotConfigured as exc:
        candidate.status = "unavailable"
        candidate.problems.append(exc.message)
    except ValidationError as exc:
        candidate.status = "needs_input"
        for error in exc.errors():
            path = ".".join(map(str, error["loc"]))
            if error["type"] == "missing":
                candidate.required.append(path)
            else:
                candidate.problems.append(f"{path or 'options'}: {error['msg']}")
    except PergamonError as exc:
        candidate.status = "needs_input"
        candidate.problems.append(f"{exc.message}: {exc.details}")
    if candidate.status != "ready":
        candidate.accepted = sorted(cap.input_model.model_fields)
        candidate.input_schema = registry.input_schema(adapter, cap)
    return candidate


def prepare(registry: ProviderRegistry, request: PlanRequest) -> TaskPlan:
    task = request.task
    if alt := requested_alternative(task):
        call = RecordCall(provider=alt.provider, capability=alt.capability, options=request.inputs)
        try:
            candidate = _check(registry, call)
        except PergamonError as exc:
            return TaskPlan(route="unmatched", calls=[], candidates=[], guidance=exc.message)
        return TaskPlan(
            route="alternative",
            alternative=alt,
            candidates=[candidate],
            calls=[call] if candidate.status == "ready" and alt.fit != "gap" else [],
            guidance=f"{alt.value} {alt.missing} Review the example separately. "
            "Only your own inputs are used in calls.",
        )
    postal_weather = False
    proposed = _reference(task)
    direct = bool(proposed)
    gaps: list[NotCoveredMatch] = []
    if exact_id := registry.exact_capability(task):
        proposed = [
            RecordCall(provider=exact_id[0], capability=exact_id[1], options=request.inputs)
        ]
    elif not direct and not alternative_name(task) and not re.search(r"://|^\d+$", task):
        # Before truncation, prefer compatible operations within the same source.
        # Explicit identifiers are never redirected to a different operation.
        limit = request.candidates
        if request.inputs and ":" not in task:
            limit = sum(len(a.descriptor.capabilities) for a in registry.all())
        matches = registry.rank_capabilities(
            task, limit=limit, facts=not request.as_question
        )
        exact = [m for m in matches if task.lower() in {f"{m[0]}:{m[1]}", f"{m[0]}.{m[1]}"}]
        gaps = [] if exact else registry.not_covered(task)
        proposed = [
            RecordCall(provider=m[0], capability=m[1], options=request.inputs)
            for m in (exact if ":" in task else exact or ([] if gaps else matches))
        ]
        if (
            not exact
            and set(request.inputs) == {"country", "postal_code"}
            and re.search(r"\b(?:zip(?:code)?|postal code|postcode)\b", task, re.I)
            and re.search(r"\b(?:weather|temperature|forecast)\b", task, re.I)
        ):
            # Both the question and the typed inputs identify a postal lookup.
            # It remains the first step even if unrelated station results rank higher.
            key = ("zippopotam", "postal.lookup")
            if ":" not in task and registry.exact_capability(":".join(key)) == key:
                postal = RecordCall(provider=key[0], capability=key[1], options=request.inputs)
                if _check(registry, postal).status == "ready":
                    proposed = [postal, *(call for call in proposed if call != postal)]
                    postal_weather = True
        if request.inputs and not exact:
            for i in range(min(len(proposed), request.candidates)):
                call = proposed[i]
                if _check(registry, call).status == "ready":
                    continue
                for j in range(i + 1, len(proposed)):
                    other = proposed[j]
                    if (
                        other.provider == call.provider
                        and _check(registry, other).status == "ready"
                    ):
                        proposed[i], proposed[j] = other, call
                        break
            proposed = proposed[: request.candidates]
    if not proposed:
        return TaskPlan(
            route="unmatched",
            candidates=[],
            calls=[],
            guidance=" ".join(_no_source(gap) for gap in gaps)
            or "No match. Describe the data needed or use provider:capability.",
        )
    checked = [_check(registry, call) for call in proposed]
    if direct and request.inputs:
        for candidate in checked:
            candidate.status = "needs_input"
            candidate.problems.append("Omit inputs for a fixed identifier or URL.")
    calls = [call for call, c in zip(proposed, checked, strict=True) if c.status == "ready"]
    if calls:
        guidance = (
            "Read the postal lookup first. Confirm the place and use its related weather "
            "call for the forecast. No publisher has been contacted."
            if postal_weather
            else "Review the sources, then pass selected calls to read_records. "
            "Ready means locally validated, not fetched."
        )
    else:
        guidance = "Resolve the missing inputs or configuration, then plan again."
    if not direct and not exact_id:
        if calls and not request.inputs:
            guidance += (
                " These calls set no option from the question. Add its names, places and limits "
                "as inputs."
            )
        guidance += open_conditions(not_applied(task, request.inputs), checked)
    return TaskPlan(
        route="identifier" if direct else "discovery",
        candidates=checked,
        calls=calls,
        guidance=guidance,
    )
