"""Select cited records on the existing gateway and retain partial evidence."""

from __future__ import annotations

from pergamon.intent import decide
from pergamon.planning import PlanRequest
from pergamon.questions import AskRequest, Coverage, Report
from pergamon.research import RecordsRequest, Research
from pergamon.tables import check_previous, finish, record_row


async def ask(service: Research, request: AskRequest, request_id: str) -> Report:
    check_previous(request)
    plan, route = decide(service.registry, PlanRequest(task=request.question, candidates=3))
    recipe = request.model_copy(update={"previous": None, "preview": False, "fresh": False})
    coverage = Coverage(scope=route.scope if route else "No automatic research")
    report = Report(
        status="preview",
        recipe=recipe,
        question=request.question,
        guidance=plan.guidance,
        coverage=coverage,
        calls=plan.calls,
        alternatives=route.alternatives if route else [],
    )
    if not plan.calls:
        report.status = "unsupported" if plan.route == "unmatched" else "clarify"
        return report
    if request.preview:
        return report
    calls = plan.calls[: request.max_calls]
    if request.fresh or request.previous:
        calls = [c.model_copy(update={"cache_ttl_seconds": 0}) for c in calls]
    result = await service.read(
        RecordsRequest(calls=calls, limit=min(request.limit, 20)), request_id
    )
    report.sources = result.sources
    report.rows = [record_row(i, r) for i, s in enumerate(result.sources) for r in s.records]
    report.status = result.status
    return finish(report, request)
