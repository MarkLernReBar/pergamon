"""Portable research steps with explicit, cited follow-ups. No expression language."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_serializer,
    model_validator,
)

from pergamon.contracts import ErrorDetail
from pergamon.documents import DocumentReport, DocumentRequest, read_document
from pergamon.errors import PergamonError
from pergamon.http import HttpGateway
from pergamon.questions import Row, RowKey
from pergamon.research import Limit, Query, Research
from pergamon.resolution import EntityInput, Resolution, compare
from pergamon.workflow_models import Company, CompanyInputs, Erate, WorkflowReport, WorkflowRequest
from pergamon.workflows import run_workflow

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]*$")]


class ReadAttachments(BaseModel, extra="forbid"):
    step: Name
    application: str | None = Field(default=None, pattern=r"^[0-9]+$")
    phrase: Query
    max_files: Limit = 5


class FollowCompany(BaseModel, extra="forbid"):
    step: Name
    row: RowKey
    filings: Literal["sec", "edgar-snapshot"] | None = None


class InvestigationRecipe(BaseModel, extra="forbid"):
    version: Literal[1]
    steps: dict[Name, WorkflowRequest] = Field(min_length=1, max_length=20)
    attachments: list[ReadAttachments] = Field(default_factory=list, max_length=20)
    companies: list[FollowCompany] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_steps(self) -> Self:
        for name, step in self.steps.items():
            if step.model_fields_set - {"workflow", "inputs", "limit"}:
                raise ValueError(f"Step {name} can contain only workflow, inputs and limit.")
        for check in self.attachments:
            if not isinstance(self.steps.get(check.step), Erate):
                raise ValueError(f"{check.step} must refer to an E-rate step.")
        if sum(check.max_files for check in self.attachments) > 20:
            raise ValueError("Read up to 20 attachments per investigation.")
        for follow in self.companies:
            if follow.step not in self.steps:
                raise ValueError(f"Unknown company source step {follow.step}.")
        return self

    @field_serializer("steps")
    def recipes(self, steps: dict[str, WorkflowRequest]) -> dict[str, dict[str, JsonValue]]:
        return {
            name: step.model_dump(
                mode="json", include={"workflow", "inputs", "limit"}, exclude_none=True
            )
            for name, step in steps.items()
        }


class AttachmentFinding(BaseModel, extra="forbid"):
    step: str
    row: str
    application: str
    phrase: str
    document: DocumentReport | None = None
    error: ErrorDetail | None = None
    proposal_dates: list[date] = Field(default_factory=list)


class CompanyLink(BaseModel, extra="forbid"):
    step: str
    row: str
    identifier: Literal["lei", "cik"]
    value: str | None = None
    decision: Resolution
    target: str | None = None


class InvestigationReport(BaseModel, extra="forbid"):
    status: Literal["preview", "complete", "partial", "empty", "failed"]
    recipe: InvestigationRecipe
    reports: dict[str, WorkflowReport]
    documents: list[AttachmentFinding] = Field(default_factory=list)
    links: list[CompanyLink] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    guidance: str = (
        "Cite each step separately. A shared identifier supports a link, not every assertion "
        "about the linked company. Check original documents and amendments for current dates."
    )


# Only dates attached to an explicit submission label qualify. A nearby question date,
# contract date or a second year elsewhere on the page does not qualify.
_PROPOSAL = re.compile(
    r"\bdeadline for (?:submission|vendors to submit proposals)\b[\s*:–-]+"
    r"([a-z]+ \d{1,2}, \d{4})\b",
    re.I,
)


def proposal_dates(doc: DocumentReport) -> list[date]:
    dates: set[date] = set()
    for match in doc.matches:
        for raw in _PROPOSAL.findall(match.excerpt):
            try:
                dates.add(datetime.strptime(raw, "%B %d, %Y").date())
            except ValueError:
                continue
    return sorted(dates)


async def _read_files(
    http: HttpGateway, result: InvestigationReport, check: ReadAttachments
) -> None:
    selected: list[tuple[Row, str]] = []
    for row in result.reports[check.step].rows:
        if not row.key.startswith("rfp:") or "rfp_documents" not in row.fields:
            continue
        app = str(row.fields["application_number"].value)
        if check.application is None or check.application == app:
            selected.append((row, app))
    if not selected:
        result.gaps.append(f"{check.step}: no listed attachment in this selection. Check the page.")
    if len(selected) > check.max_files:
        result.gaps.append(
            f"{check.step}: checked only {check.max_files} of {len(selected)} files."
        )
    for row, app in selected[: check.max_files]:
        finding = AttachmentFinding(
            step=check.step, row=row.key, application=app, phrase=check.phrase
        )
        value = row.fields["rfp_documents"].value
        url = value.get("url") if isinstance(value, dict) else None
        try:
            request = DocumentRequest.model_validate({"url": url, "phrase": check.phrase})
            doc = await read_document(http, request)
        except ValidationError as exc:
            finding.error = ErrorDetail(code="invalid_attachment", message=exc.errors()[0]["msg"])
        except PergamonError as exc:
            finding.error = ErrorDetail.from_exception(exc)
        else:
            finding.document = doc
            finding.proposal_dates = proposal_dates(doc)
            if doc.truncated or doc.status == "no_text":
                result.gaps.append(f"{row.key}: incomplete text. Inspect the original file.")
        if finding.error:
            result.gaps.append(f"{row.key}: {finding.error.message}")
        result.documents.append(finding)


def _party(row: Row) -> EntityInput:
    name = row.fields.get("title")
    ids = row.fields.get("identifiers")
    values = ids.value if ids and isinstance(ids.value, dict) else {}
    return EntityInput(
        name=str(name.value) if name else "",
        identifiers={k: v for k, v in values.items() if isinstance(v, str)},
    )


async def _company(
    service: Research,
    result: InvestigationReport,
    follow: FollowCompany,
    *,
    fresh: bool,
    request_id: str,
) -> None:
    origin = result.reports[follow.step]
    row = next((r for r in origin.rows if r.key == follow.row), None)
    subject = _party(row) if row else None
    for key in ("lei", "cik"):
        if key == "cik" and not follow.filings:
            continue
        value = subject.identifiers.get(key) if subject else None
        link = CompanyLink(
            step=follow.step,
            row=follow.row,
            identifier="lei" if key == "lei" else "cik",
            value=value,
            decision=Resolution(
                status="unresolved", reason=f"No usable {key.upper()} on this row."
            ),
        )
        result.links.append(link)
        if (
            not subject
            or not value
            or not row
            or row.fields["identifiers"].confidence == "candidate"
        ):
            result.gaps.append(f"{follow.row}: {link.decision.reason} Confirm the entity first.")
            continue
        try:
            inputs = (
                CompanyInputs(lei=value)
                if key == "lei"
                else CompanyInputs(cik=value, source=follow.filings)
            )
            job = Company(workflow="company", inputs=inputs, fresh=fresh, limit=origin.recipe.limit)
            target = await run_workflow(service, job, request_id)
        except (ValidationError, PergamonError) as error:
            link.decision.reason = str(error)
        else:
            label = f"{follow.step}.{key}.{len(result.links)}"
            result.reports[label] = target
            link.target = label
            link.decision.reason = "The register returned no matching profile."
            if target.rows:
                profile = _party(target.rows[0])
                if key == "lei":
                    link.decision = compare(subject, profile)
                elif (
                    profile.identifiers.get("cik") == value.zfill(10)
                    and "issuer" not in target.rows[0].gaps
                ):
                    link.decision = Resolution(
                        status="match", reason="The issuer profile carries this CIK."
                    )
        if link.decision.status != "match":
            result.gaps.append(f"{follow.row}: {link.decision.reason}")


async def investigate(
    service: Research,
    http: HttpGateway,
    recipe: InvestigationRecipe,
    *,
    preview: bool = False,
    fresh: bool = False,
    request_id: str = "local",
) -> InvestigationReport:
    reports = {
        name: await run_workflow(service, step.model_copy(update={"preview": True}), request_id)
        for name, step in recipe.steps.items()
    }
    result = InvestigationReport(status="preview", recipe=recipe, reports=reports)
    if preview:
        result.guidance = (
            "Offline preview. After the starting calls, follow only the identifiers and "
            "Form 470 attachments selected in the recipe, subject to the stated file limits."
        )
        return result
    for name, step in recipe.steps.items():
        result.reports[name] = await run_workflow(
            service, step.model_copy(update={"fresh": fresh}), request_id
        )
    for follow in recipe.companies:
        await _company(service, result, follow, fresh=fresh, request_id=request_id)
    for check in recipe.attachments:
        await _read_files(http, result, check)
    for app in sorted({doc.application for doc in result.documents}):
        dates = {
            day for doc in result.documents if doc.application == app for day in doc.proposal_dates
        }
        if len(dates) > 1:
            result.gaps.append(
                f"{app}: conflicting proposal dates. Check amendments before relying on one."
            )
    statuses = {item.status for item in result.reports.values()}
    if not any(report.rows for report in result.reports.values()):
        result.status = "failed" if "failed" in statuses else "empty"
    elif result.gaps or statuses != {"complete"}:
        result.status = "partial"
    else:
        result.status = "complete"
    return result
