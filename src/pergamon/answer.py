"""Select cited records on the existing gateway and retain partial evidence."""

from __future__ import annotations

from pergamon.intent import decide
from pergamon.planning import PlanRequest
from pergamon.questions import AskRequest, Coverage, Fact, Report, Row
from pergamon.research import Record, RecordsRequest, Research


def record_row(index: int, record: Record) -> Row:
    fields: dict[str, Fact] = {}
    data = record.model_dump(mode="json", exclude_none=True)
    for key in ("id", "title", "url", "kind", "identifiers"):
        if key in data and data[key] != {}:
            fields[key] = Fact(value=data[key], source=index, record_id=record.id, path=key)
    for name, value in record.facts.items():
        if value is not None:
            key = name if name not in fields else "facts." + name
            fields[key] = Fact(value=value, source=index, record_id=record.id, path="facts." + name)
    return Row(key=record.id, fields=fields)


async def ask(service: Research, request: AskRequest, request_id: str) -> Report:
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
    if request.fresh:
        calls = [c.model_copy(update={"cache_ttl_seconds": 0}) for c in calls]
    result = await service.read(
        RecordsRequest(calls=calls, limit=min(request.limit, 20)), request_id
    )
    report.sources = result.sources
    report.rows = [record_row(i, r) for i, s in enumerate(result.sources) for r in s.records]
    report.status = result.status
    return Report.model_validate(report.model_dump())
