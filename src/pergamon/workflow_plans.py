"""Prepare a portable research action locally, without inventing missing inputs."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, JsonValue, ValidationError

from pergamon.errors import PergamonError
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall
from pergamon.workflow_models import parse_workflow_request
from pergamon.workflows import list_workflows, plan_workflow


class ResearchAction(BaseModel, extra="forbid"):
    """Arguments that can be passed directly to the MCP research tool."""

    topic: Literal["workflow"] = "workflow"
    query: str
    inputs: dict[str, JsonValue]
    preview: Literal[True] = True


class WorkflowPlan(BaseModel, extra="forbid"):
    name: str
    scope: str
    status: Literal["ready", "clarify", "unavailable"]
    research: ResearchAction | None = None
    required: list[str] = []
    problems: list[str] = []
    input_schema: dict[str, JsonValue] | None = None


_BOARD_FIELD = {
    "greenhouse": "board_token",
    "ashby": "board_name",
    "workable": "account",
    "lever": "site",
}


def workflow_intent(
    task: str, inputs: dict[str, JsonValue], reference: list[RecordCall]
) -> tuple[str, dict[str, JsonValue]] | None:
    """Require an explicit workflow name or a distinctive task with a bounded scope."""
    if named := re.fullmatch(r"workflow[: ]+([\w-]+)", task, re.I):
        return named[1].lower(), inputs
    if re.search(r"\be-?rate\b", task, re.I) and re.search(
        r"\b(?:internet|bids?|requests?|470|schools?|libraries)\b", task, re.I
    ):
        return "erate", inputs
    if not re.search(r"\b(?:job|posting) descriptions?\b", task, re.I):
        return None
    fields = dict(inputs)
    if len(reference) == 1:
        call = reference[0]
        key = _BOARD_FIELD.get(call.provider)
        if key and key in call.options and "job_id" not in call.options:
            if ("provider" in fields and fields["provider"] != call.provider) or (
                "board" in fields and fields["board"] != call.options[key]
            ):
                # Conflicting identifiers must be resolved before choosing an employer.
                fields.pop("board", None)
                fields.pop("provider", None)
            else:
                fields.update(provider=call.provider, board=call.options[key])
    phrases = re.findall(r'["“]([^"“”]+)["”]', task)
    if len(phrases) == 1:
        fields.setdefault("description", phrases[0])
    return "hiring", fields


def propose(
    registry: ProviderRegistry, name: str, inputs: dict[str, JsonValue], *, need_phrase: bool
) -> WorkflowPlan | None:
    info = next((i for i in list_workflows() if i.id == name), None)
    if not info:
        return None
    result = WorkflowPlan(name=name, scope=info.scope, status="clarify")
    if need_phrase and not inputs.get("description"):
        result.required.append("description")
    try:
        request = parse_workflow_request({"workflow": name, "inputs": inputs, "preview": True})
        calls, _ = plan_workflow(request)
        for call in calls:
            registry.validate(call)
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_input=False):
            loc = error["loc"]
            path = ".".join(map(str, loc[2:] if loc[:2] == (name, "inputs") else loc))
            if error["type"] == "missing":
                result.required.append(path)
            else:
                result.problems.append(f"{path or 'inputs'}: {error['msg']}")
    except PergamonError as exc:
        result.status = "unavailable"
        result.problems.append(exc.message)
    else:
        if not result.required:
            result.status = "ready"
            result.research = ResearchAction(
                query=name, inputs=request.inputs.model_dump(mode="json", exclude_none=True)
            )
            return result
    result.input_schema = info.input_schema
    return result
