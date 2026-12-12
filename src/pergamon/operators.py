"""Identify a public project's nonprofit operator via linked registry identifiers."""

from __future__ import annotations

import re

from pergamon.intents import Route, call
from pergamon.questions import Link, Row
from pergamon.run import Pick, Run


class OperatorRoute(Route):
    project: str


def interpret(text: str) -> OperatorRoute | None:
    if not re.search(r"\b(?:IRS|EIN|employer identification number)\b", text, re.I):
        return None
    match = re.search(
        r"\b(?:non[- ]?profit|charity|foundation)(?: organization)? "
        r"(?:(?:that|which) )?(?:operates|runs|hosts|operating|running|hosting) "
        r"([\w][\w &'’.-]{1,80}?)(?=\s+(?:and|in|based|what|which)\b|[,?!:;–—]|$)",
        text,
        re.I,
    )
    if not match:
        return None
    name = match[1].rstrip(". ")
    if len(name) < 2:
        return None
    return OperatorRoute(
        project=name,
        kind="company",
        calls=[call("wikidata", "entities.search", query=name, limit=5)],
        scope="Reported project operators linked by EIN to US nonprofit records",
    )


def _key(pick: Pick) -> str:
    return pick.record.identifiers.get("wikidata", "")


def _organization(project: Pick, operator: Pick, registry: Pick) -> Row:
    row = registry.row()
    row.fields.update(
        {
            "project": project.fact("title"),
            "listed_operators": project.fact("facts.operator_ids"),
            "operator": operator.fact("title"),
            "operator_id": operator.fact("identifiers.wikidata"),
            "operator_ein": operator.fact("identifiers.ein"),
        }
    )
    row.links["operator"] = Link(
        status="match",
        fields=["listed_operators", "operator_id"],
        reason="The project lists this Wikidata ID as an operator.",
    )
    row.links["tax_registration"] = Link(
        status="match",
        fields=["operator_ein", "identifiers"],
        reason="The operator and the nonprofit register list the same EIN.",
    )
    return row


async def collect(run: Run, route: OperatorRoute) -> list[Row]:
    projects = [
        p
        for p in await run.read(route.calls[0], 5)
        if p.record.title.casefold() == route.project.casefold() and _key(p)
    ]
    if len(projects) != 1:
        run.note("The project needs an unambiguous catalog identifier.", incomplete=True)
        return []
    identifier = _key(projects[0])
    found = await run.read(
        call("wikidata", "entities.get", id=identifier), 1, columns=("operator_ids",)
    )
    if not found or _key(found[0]) != identifier:
        return []
    project = found[0]
    choices = project.record.facts.get("operator_ids")
    if not isinstance(choices, list) or not choices:
        run.note("The project has no usable published operator identifiers.")
        return []
    run.note(
        "Only published, unexpired operator claims with an EIN can be checked here. "
        "A matching record does not establish an exclusive operator or current tax status."
    )
    if "operator_ids" in project.record.shortened:
        run.note("The operator list was truncated.", incomplete=True)
    calls = [call("wikidata", "entities.get", id=qid) for qid in choices if isinstance(qid, str)]
    pages = await run.read_many(calls, 1)
    rows: list[Row] = []
    for query, page in zip(calls, pages, strict=False):
        if not page or _key(page[0]) != query.options["id"]:
            run.note("One operator record could not be checked.", incomplete=True)
            continue
        operator = page[0]
        ein = operator.record.identifiers.get("ein")
        if not ein:
            run.note("An operator lacks an unambiguous US employer ID.")
            continue
        records = await run.read(
            call("propublica-nonprofits", "organizations.get", ein=ein.replace("-", "")), 1
        )
        if not records or records[0].record.identifiers.get("ein") != ein:
            run.note(
                "The nonprofit register did not corroborate an operator's EIN.", incomplete=True
            )
            continue
        row = _organization(project, operator, records[0])
        if any(previous.key == row.key for previous in rows):
            run.note("Multiple operator IDs share this tax registration.", incomplete=True)
            continue
        rows.append(row)
    return rows[: run.request.limit or 10]
