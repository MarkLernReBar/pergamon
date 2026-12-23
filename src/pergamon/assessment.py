"""Assess requested fields from cited cells, independently of whether a read succeeded."""

from __future__ import annotations

import csv
import io
import re
from typing import Literal

from pydantic import BaseModel

from pergamon.answers import AnswerPage, answer_csv
from pergamon.objectives import Objective
from pergamon.questions import Row
from pergamon.tables import _citation, _csv_text, plain_lines
from pergamon.web_evidence import WebAssessment, WebObservation, assess_web
from pergamon.workflow_models import Erate, WorkflowReport

State = Literal["supported", "candidate", "ambiguous", "unresolved", "partial"]


class Reference(BaseModel, extra="forbid"):
    key: str
    field: str
    record_id: str
    path: str


class Claim(BaseModel, extra="forbid"):
    field: str
    state: State
    reason: str
    references: list[Reference]


class Assessment(BaseModel, extra="forbid"):
    objective: Objective
    state: State
    claims: list[Claim]
    web: WebAssessment | None = None


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def _contacts(row: Row, goal: Objective) -> set[str]:
    """Select contact blocks locally. Never substitute a generic inbox or a similar role."""
    prefixes = set()
    for key, name in row.fields.items():
        if not re.fullmatch(r"contact\.\d+\.name", key):
            continue
        if goal.record_id and name.record_id != goal.record_id:
            continue
        if goal.person_name and _normalized(str(name.value)) != _normalized(goal.person_name):
            continue
        prefix = key.removesuffix("name")
        if goal.role:
            roles = row.fields.get(prefix + "roles")
            if (
                not roles
                or not isinstance(roles.value, list)
                or not any(_normalized(str(v)) == _normalized(goal.role) for v in roles.value)
            ):
                continue
        prefixes.add(prefix)
    return prefixes


def focus(page: AnswerPage, report: WorkflowReport, goal: Objective) -> None:
    if goal.kind not in {"person", "position"}:
        return
    rows = {row.key: row for row in report.rows}
    for item in page.rows:
        row = rows[item.key]
        contacts = _contacts(row, goal)
        item.facts = {
            k: cell.value
            for k, cell in row.fields.items()
            if k in ("website", "headquarters") or k.startswith(tuple(contacts))
        }
        item.listed_people = len(contacts)
        visible = {cell.record_id for k, cell in row.fields.items() if k in item.facts}
        item.provenance = [
            p for p in item.provenance if p.kind != "person" or p.record_id in visible
        ]


def _fields(row: Row, goal: Objective, field: str) -> list[str]:
    if goal.kind == "record":
        return [field] if field in row.fields else []
    if field in {"organization.website", "organization.phone"}:
        key = field.split(".")[1]
        return [key] if key in row.fields else []
    if field in {"person.work_email", "position.holder", "organization.contacts", "person.role"}:
        if field.startswith("person.") and not goal.person_name:
            return []
        targets = {"person.work_email": ("email", "emails"), "person.role": ("roles",)}.get(
            field, ("name",)
        )
        return [
            k
            for prefix in sorted(_contacts(row, goal))
            for suffix in targets
            if (k := prefix + suffix) in row.fields
            and row.fields[k].record_id == row.fields[prefix + "name"].record_id
        ]
    if goal.kind == "notice" and field == "contact_email" and field in row.fields:
        return [field]
    return []


def _claim(
    goal: Objective, field: str, report: WorkflowReport | None, web: WebAssessment | None
) -> Claim:
    references: list[Reference] = []
    values: set[str] = set()
    candidate = conflict = False
    if report:
        for row in report.rows:
            for key in _fields(row, goal, field):
                cell = row.fields[key]
                if goal.record_id and cell.record_id != goal.record_id:
                    continue
                if cell.value in (None, "", []):
                    continue
                references.append(
                    Reference(key=row.key, field=key, record_id=cell.record_id, path=cell.path)
                )
                candidate |= cell.confidence == "candidate" or report.recipe.workflow == "prospect"
                conflict |= key in row.conflicts
                for value in cell.value if isinstance(cell.value, list) else [cell.value]:
                    values.add(_normalized(str(value)))
    if field == "person.work_email" and web:
        values.update(_normalized(m.value) for m in web.matches)
        candidate |= bool(web.matches)
    state: State = "unresolved"
    reason = "No cited value for this field in the evidence read so far."
    if conflict or (field in ("person.work_email", "position.holder") and len(values) > 1):
        state = "ambiguous"
        reason = "Conflicting or multiple candidates. Retain the alternatives for review."
    elif candidate:
        state = "candidate"
        reason = "Published association only. Verify identity, current role and address separately."
    elif references:
        state = "supported"
        reason = "The cited records report this field within their stated scope."
        if goal.kind == "notice":
            reason = "Published buyer organization contact for this notice only."
            if report and any(s.status != "ok" for s in report.sources):
                state = "partial"
                reason += " Some requested notices have no usable result."
    elif goal.kind == "notice":
        reason = "A notice is not a contact. Check returned buyer actions and their source status."
    return Claim(field=field, state=state, reason=reason, references=references)


def assess(
    goal: Objective,
    report: WorkflowReport | None = None,
    observations: list[WebObservation] | None = None,
) -> Assessment:
    web = None
    if observations and goal.person_name and "person.work_email" in goal.fields:
        web = assess_web(observations, person_name=goal.person_name, domain=goal.domain)
    claims = [_claim(goal, field, report, web) for field in goal.fields]
    if observations and goal.kind == "page":
        for claim in claims:
            if claim.field == "excerpt":
                claim.state = "candidate"
                claim.reason = "Externally supplied text for this URL. Read part=observations."
    states = {claim.state for claim in claims}
    state: State = (
        "ambiguous"
        if "ambiguous" in states
        else (claims[0].state if len(states) == 1 else "partial")
    )
    return Assessment(objective=goal, state=state, claims=claims, web=web)


def export_table(report: WorkflowReport, assessment: Assessment | None) -> str:
    """Values and one link per row. Targeted and application exports are already compact."""
    if isinstance(report.recipe, Erate) or (
        assessment and assessment.objective.kind in ("person", "position", "record")
    ):
        return export_answers(report, assessment)
    return "".join(plain_lines(report))


def export_answers(report: WorkflowReport, assessment: Assessment | None) -> str:
    """Scope targeted exports to requested facts. Keep ordinary workflow CSV unchanged."""
    if not assessment or assessment.objective.kind not in ("person", "position", "record"):
        return answer_csv(report)
    rows = {row.key: row for row in report.rows}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["objective", "claim", "state", "key", "field", "value", "citation", "reason"])
    goal = assessment.objective.model_dump_json(exclude_none=True)
    for claim in assessment.claims:
        for ref in claim.references:
            cell = rows[ref.key].fields[ref.field]
            source = _citation(report.sources[cell.source], cell)
            writer.writerow(
                [
                    goal,
                    _csv_text(claim.field),
                    claim.state,
                    _csv_text(ref.key),
                    _csv_text(ref.field),
                    _csv_text(cell.value),
                    _csv_text(source),
                    claim.reason,
                ]
            )
        if claim.field == "person.work_email" and assessment.web and assessment.web.matches:
            for match in assessment.web.matches:
                writer.writerow(
                    [
                        goal,
                        claim.field,
                        claim.state,
                        "",
                        "external",
                        _csv_text(match.value),
                        match.model_dump_json(),
                        claim.reason,
                    ]
                )
        elif not claim.references:
            writer.writerow(
                [goal, _csv_text(claim.field), claim.state, "", "", "", "", claim.reason]
            )
    return out.getvalue()
