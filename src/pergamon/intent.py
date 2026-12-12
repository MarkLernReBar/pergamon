"""Plan from grounded inputs. Never run a discovery hit solely because it has defaults."""

from __future__ import annotations

import re

from pergamon.intents import Route, call, contractors
from pergamon.planning import PlanRequest, TaskPlan, _check, _reference, prepare
from pergamon.registry import ProviderRegistry


def interpret(question: str) -> Route | None:
    if re.search(r"://", question):
        return None
    if cohort := contractors.interpret(question):
        return cohort
    ein = set(re.findall(r"\b(?:EIN\s*[:#]?\s*)?(\d{2}-\d{7})\b", question, re.I))
    ein.update(re.findall(r"\bEIN\s*[:#]?\s*(\d{9})\b", question, re.I))
    if ein and re.search(r"\b(?:EIN|non-?profit|tax.exempt|charity)\b", question, re.I):
        return Route(
            calls=[
                call("propublica-nonprofits", "organizations.get", ein=n.replace("-", ""))
                for n in sorted(ein)
            ],
            scope="US nonprofit registration by EIN",
        )
    return None


def decide(registry: ProviderRegistry, request: PlanRequest) -> tuple[TaskPlan, Route | None]:
    original = prepare(registry, request)
    if request.inputs or registry.exact_capability(request.task) or _reference(request.task):
        return original, Route(calls=original.calls) if original.calls else None
    if original.route == "alternative":
        return original, None
    route = interpret(request.task)
    if not route:
        original.calls = []
        original.guidance = (
            "Specify a supported public lookup, including the subject and its identifier."
            if original.candidates
            else "No supported public lookup identified."
        )
        return original, None
    checked = [_check(registry, c) for c in route.calls]
    ready = [c for c, match in zip(route.calls, checked, strict=True) if match.status == "ready"]
    seen = {(c.provider, c.capability) for c in checked}
    others = [c for c in original.candidates if (c.provider, c.capability) not in seen]
    guidance = (
        route.clarify
        or route.unsupported
        or (
            route.scope
            if len(ready) == len(checked)
            else "Check input fields or source configuration."
        )
    )
    return TaskPlan(
        route="unmatched" if route.unsupported else "discovery",
        candidates=(checked + others)[: request.candidates],
        calls=ready if len(ready) == len(checked) else [],
        guidance=guidance,
    ), route


def plan_question(registry: ProviderRegistry, request: PlanRequest) -> TaskPlan:
    return decide(registry, request)[0]
