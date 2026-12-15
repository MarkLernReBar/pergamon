"""FCC E-rate Form 470 requests and each applicant's prior funded FRNs, from USAC Data Hub.

One Socrata query on the Form 470 line-level view returns exactly one row per application
(distinct application with its entity, certification and PDF), because the eligibility
filters - Category 1 internet-access lines on a Certified form - collapse service lines.
A second query joins the same billing entity numbers to prior-year funded FRN lines.
"""

from __future__ import annotations

import re
from datetime import timedelta

from pydantic import JsonValue

from pergamon.questions import Investigation, Link, Row
from pergamon.research import RecordCall
from pergamon.run import Pick, TableRun
from pergamon.workflow_models import Erate, ErateInputs, WorkflowReport

SITE = "usac"
APPLICATIONS_DATASET = "jt8s-3q52"
FUNDED_DATASET = "qdmp-ygft"
PDF_ORIGIN = "https://publicdata.usac.org/"

# Published field values; the workflow never invents a bid or replacement deadline.
_INTERNET_FUNCTION = "internet access and data transmission service"
_CATEGORY_ONE = "Category 1"
_PRIOR_SERVICE_TYPE = "Data Transmission and/or Internet Access"
_FUNDED_WINDOW = 20
# Snapshot.entries holds at most 1,000 cited rows, including the applicants.
MAX_ROWS = 1_000
FUNDING_CALLS = MAX_ROWS // _FUNDED_WINDOW

# Safe projection only: the dataset also carries contact and address fields that stay out.
_APPLICATION_SELECT = (
    "distinct application_number,billed_entity_number,billed_entity_name,billed_entity_city,"
    "billed_entity_state,applicant_type,certified_date_time,form_version,form_pdf"
)
_COUNT_SELECT = "count(distinct application_number) as applications"
_FUNDED_SELECT = (
    "distinct funding_request_number,ben,organization_name,funding_year,form_version,"
    "form_471_frn_status_name,form_471_service_type_name,spin_name,service_start_date,"
    "contract_expiration_date,has_voluntary_extension"
)
RECORD_COLUMNS = (
    "application_number",
    "billed_entity_number",
    "billed_entity_name",
    "billed_entity_city",
    "billed_entity_state",
    "applicant_type",
    "certified_date_time",
    "form_version",
    "form_pdf",
    "applications",
    "funding_request_number",
    "ben",
    "organization_name",
    "funding_year",
    "form_471_frn_status_name",
    "form_471_service_type_name",
    "spin_name",
    "service_start_date",
    "contract_expiration_date",
    "has_voluntary_extension",
)


def _applications_where(f: ErateInputs) -> str:
    end_exclusive = f.end_date + timedelta(days=1)
    return (
        f"funding_year='{f.funding_year}' AND billed_entity_state='{f.state}' "
        f"AND certified_date_time >= '{f.start_date.isoformat()}T00:00:00' "
        f"AND certified_date_time < '{end_exclusive.isoformat()}T00:00:00' "
        f"AND fcc_form_470_status='Certified' AND service_category='{_CATEGORY_ONE}' "
        f"AND lower(function)='{_INTERNET_FUNCTION}'"
    )


def applications_call(f: ErateInputs, limit: int) -> RecordCall:
    """One page of the eligible applications, ordered by certification, newest first."""
    return RecordCall(
        provider="socrata",
        capability="records.query",
        options={
            "site": SITE,
            "dataset_id": APPLICATIONS_DATASET,
            "select": _APPLICATION_SELECT,
            "where": _applications_where(f),
            "order": "certified_date_time DESC,application_number DESC",
            "limit": limit,
            "offset": (f.page - 1) * limit,
        },
    )


def applications_count_call(f: ErateInputs) -> RecordCall:
    """The number of eligible applications in the window, so a page is never a false zero."""
    return RecordCall(
        provider="socrata",
        capability="records.query",
        options={
            "site": SITE,
            "dataset_id": APPLICATIONS_DATASET,
            "select": _COUNT_SELECT,
            "where": _applications_where(f),
            "limit": 2,
        },
    )


def funded_call(bens: list[str], prior_year: int) -> RecordCall:
    """Funded prior-year FRN lines for one page of billed entity numbers."""
    listed = ",".join(f"'{ben}'" for ben in sorted(bens))
    return RecordCall(
        provider="socrata",
        capability="records.query",
        options={
            "site": SITE,
            "dataset_id": FUNDED_DATASET,
            "select": _FUNDED_SELECT,
            "where": (
                f"ben in ({listed}) AND form_version='Current' AND funding_year='{prior_year}' "
                f"AND form_471_frn_status_name='Funded' "
                f"AND form_471_service_type_name='{_PRIOR_SERVICE_TYPE}'"
            ),
            "order": "ben,funding_request_number",
            "limit": _FUNDED_WINDOW,
        },
    )


def _count(values: list[JsonValue]) -> int | None:
    for value in values:
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            return int(value)
    return None


def _pdf_gap(application_number: str, value: JsonValue) -> str | None:
    """The cited PDF must be a publisher link that names this application."""
    url = value.get("url") if isinstance(value, dict) else None
    if not isinstance(url, str) or not url.startswith(PDF_ORIGIN) or application_number not in url:
        return "The publisher's Form 470 PDF link did not match this application."
    return None


async def page_rows(
    run: TableRun[WorkflowReport], request: Erate, groups: list[list[Pick]]
) -> list[Row]:
    f = request.inputs
    leads: dict[str, Pick] = {}
    for pick in groups[0]:
        application_number = pick.record.facts.get("application_number")
        if not isinstance(application_number, str) or not application_number:
            run.note("Excluded an application without an application number.", incomplete=True)
            continue
        kept = leads.get(application_number)
        # The eligibility filters leave one row per application. Prefer the Current form
        # version if the publisher ever returns both, and say so either way.
        if kept is not None and (
            pick.record.facts.get("form_version") != "Current"
            or kept.record.facts.get("form_version") == "Current"
        ):
            run.note("The publisher returned two rows for one application.", incomplete=True)
            continue
        if kept is not None:
            run.note("The publisher returned two rows for one application.", incomplete=True)
        leads[application_number] = pick

    total = _count([pick.record.facts.get("applications") for pick in groups[1]])
    if total is not None:
        run.report.coverage.total = total
    if not leads:
        if not (run.report.sources and run.report.sources[0].error):
            if total is None:
                run.note(
                    "The application count lookup failed; an empty page is not evidence "
                    "that no applications exist.",
                    incomplete=True,
                )
            else:
                run.note(f"Page {f.page} starts past the {total} matching applications.")
        return []

    if total is None:
        run.note("Could not establish the total number of applications.", incomplete=True)
    elif f.page * request.limit < total:
        run.note(f"Continue with inputs.page={f.page + 1} and limit={request.limit}.")

    bens = sorted(
        {
            ben
            for pick in leads.values()
            if isinstance(ben := pick.record.facts.get("billed_entity_number"), str)
            and re.fullmatch(r"[0-9]+", ben)
        }
    )
    by_ben: dict[str, list[Pick]] = {}
    unchecked: list[str] = []
    funding_ok = False
    if bens:
        funded = await run.read(
            funded_call(bens, f.funding_year - 1), MAX_ROWS - len(leads), columns=RECORD_COLUMNS
        )
        last = run.report.sources[-1]
        funding_ok = not (last.error or last.incomplete or last.next_call)
        if not funding_ok:
            run.note("Could not read all prior funding for this page.", incomplete=True)
        for pick in funded:
            ben = pick.record.facts.get("ben")
            frn = pick.record.facts.get("funding_request_number")
            if not isinstance(ben, str) or ben not in bens or not isinstance(frn, str) or not frn:
                run.note("Excluded a funding record with an invalid identifier.", incomplete=True)
                funding_ok = False
                continue
            by_ben.setdefault(ben, []).append(pick)

    rows: list[Row] = []
    emitted: set[str] = set()
    verified = 0
    for pick in leads.values():
        application_number = str(pick.record.facts.get("application_number"))
        lead = pick.row()
        lead.key = f"form470:{application_number}"
        if pdf_gap := _pdf_gap(application_number, pick.record.facts.get("form_pdf")):
            lead.gaps["form_pdf"] = pdf_gap
        ben = str(pick.record.facts.get("billed_entity_number") or "")
        funded_picks = by_ben.get(ben, [])
        if not funded_picks and (not funding_ok or ben not in bens):
            unchecked.append(lead.key)
            lead.gaps["prior_funding"] = "Could not check this applicant’s prior funding."
        elif not funded_picks:
            lead.gaps["prior_funding"] = (
                f"No funded {f.funding_year - 1} FRN for this billed entity in the "
                "funding-request source."
            )
        rows.append(lead)
        if not funded_picks:
            continue
        verified += 1
        for funded_pick in funded_picks:
            frn = funded_pick.record.facts.get("funding_request_number")
            child = funded_pick.row()
            child.key = f"frn:{frn}"
            if child.key in emitted:
                run.note(
                    "A funded FRN matched more than one application on this page. "
                    "It is listed under its first application only.",
                    incomplete=True,
                )
                continue
            emitted.add(child.key)
            for name in ("application_number", "billed_entity_number", "billed_entity_name"):
                cell = lead.fields.get(name)
                if cell is not None:
                    child.fields["application." + name] = cell
            child.links["application"] = Link(
                status="match",
                reason=(
                    f"The funded FRN and the Form 470 application share billed entity number {ben}."
                ),
                fields=["ben", "application.billed_entity_number"],
            )
            rows.append(child)

    run.report.coverage.investigations["prior_funding"] = Investigation(
        universe="Applications on this page",
        considered=len(leads),
        checked=len(leads) - len(unchecked),
        verified=verified,
        unchecked_keys=unchecked or None,
    )
    return rows
