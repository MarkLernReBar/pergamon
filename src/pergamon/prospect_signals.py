"""City of Chicago dated license events for prospecting: initial licenses and moves.

Two dated prospect sources read from the Chicago open-data portal's existing Socrata
records.query adapter (site ``chicago``): the licenses dataset ``r5kz-chrr`` ("Business
Licenses") for events, and the owners dataset ``ezma-pppn`` ("Business Owners") for the
listed owner of each account. The publisher defines both event types in the dataset
description (checked 2026-12-16):

- application type ``ISSUE`` is "the record associated with the initial license application";
- application type ``C_LOC`` is "a change of location record. It means the business moved";
- license status ``AAI`` "means the license was issued" (statuses ``AAC``, ``REV`` and
  ``REA`` mark cancellation, revocation and appeal).

Rows say exactly that and no more. A license event is not an opening: the publisher
records neither an opening date nor an intent, and a ``C_LOC`` record is a business that
moved, not a new business. The owner follow-up reads the account numbers of this page's
license events from ``ezma-pppn`` and publishes the listed owner names and titles
(roles) only for owner records whose account number matches a license event exactly.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from pergamon.questions import Fact, Investigation, Link, Row
from pergamon.research import RecordCall
from pergamon.run import Pick, TableRun
from pergamon.workflow_models import WorkflowReport

SITE = "chicago"
LICENSES_DATASET = "r5kz-chrr"
OWNERS_DATASET = "ezma-pppn"
ORIGIN = "https://data.cityofchicago.org/"

MODE_NEW_LICENSES = "new_licenses"
MODE_MOVES = "moves"
# Published application types, from the publisher's dataset description.
_APPLICATION_TYPES = {MODE_NEW_LICENSES: "ISSUE", MODE_MOVES: "C_LOC"}
# The only license status this workflow reads: the publisher issued the license.
_ISSUED_STATUS = "AAI"
_NAME_FIELDS = ("doing_business_as_name", "legal_name")
_CATEGORY_FIELDS = ("license_description", "business_activity")

_LICENSE_SELECT = ",".join(
    (
        "license_id",
        "account_number",
        "site_number",
        "legal_name",
        "doing_business_as_name",
        "address",
        "city",
        "state",
        "zip_code",
        "license_description",
        "business_activity",
        "license_number",
        "application_type",
        "date_issued",
        "license_start_date",
        "expiration_date",
        "license_status",
    )
)
_COUNT_SELECT = "count(*) as events,count(distinct account_number) as businesses"
# The publisher lists each owner's name in parts. The response carries the exact listed
# name as the ``contact_name`` alias so the row can cite one publisher-returned value;
# the parts stay in ``OWNER_COLUMNS`` for the same citation. ``owner_name`` holds the
# full name for entity owners and is preferred when the publisher lists it.
_OWNER_SELECT = ",".join(
    (
        "account_number",
        "doing_business_as_name",
        "owner_name",
        "owner_first_name",
        "owner_middle_initial",
        "owner_last_name",
        "owner_name_suffix",
        "owner_title",
        "trim(coalesce(owner_first_name,'') || coalesce(' ' || owner_middle_initial,'') "
        "|| coalesce(' ' || owner_last_name,'') || coalesce(' ' || owner_name_suffix,'')) "
        "as contact_name",
        ":id",
    )
)
# Projection for run.read_many on the starting license and count calls.
RECORD_COLUMNS: tuple[str, ...] = (
    "license_id",
    "account_number",
    "site_number",
    "legal_name",
    "doing_business_as_name",
    "address",
    "city",
    "state",
    "zip_code",
    "license_description",
    "business_activity",
    "license_number",
    "application_type",
    "date_issued",
    "license_start_date",
    "expiration_date",
    "license_status",
    "events",
    "businesses",
)
# Projection for the owner follow-up read.
OWNER_COLUMNS: tuple[str, ...] = (
    "account_number",
    "doing_business_as_name",
    "owner_name",
    "owner_first_name",
    "owner_middle_initial",
    "owner_last_name",
    "owner_name_suffix",
    "owner_title",
    "contact_name",
)
# The adapter returns at most 20 owner records per request.
OWNER_BATCH = 20
# Owner rows read per request, including continuation pages.
OWNER_ROWS = 100
OWNER_CALLS = OWNER_ROWS // OWNER_BATCH
# Stable key prefix: one row per distinct license event.
KEY_PREFIX = "chicago-license"


def _soql_text(value: str) -> str:
    """Double the single quotes that end a SoQL string literal."""
    return value.replace("'", "''")


def _soql_like(value: str) -> str:
    """Quote a case-folded substring for a SoQL LIKE pattern."""
    return "%" + _soql_text(value.strip().casefold()) + "%"


def _window(start_date: date, end_date: date) -> str:
    """The publisher's issued date, both window ends inclusive."""
    end_exclusive = end_date + timedelta(days=1)
    return (
        f"date_issued >= '{start_date.isoformat()}T00:00:00.000' "
        f"AND date_issued < '{end_exclusive.isoformat()}T00:00:00.000'"
    )


def _where(query: str, start_date: date, end_date: date, mode: str) -> str:
    application_type = _APPLICATION_TYPES.get(mode)
    if application_type is None:
        raise ValueError(f"mode must be {MODE_NEW_LICENSES!r} or {MODE_MOVES!r} for this source.")
    if start_date > end_date:
        raise ValueError("start_date must not follow end_date.")
    needle = _soql_like(query)
    matches = " OR ".join(
        f"lower(coalesce({field},'')) like '{needle}'"
        for field in (*_NAME_FIELDS, *_CATEGORY_FIELDS)
    )
    return (
        f"application_type='{application_type}' AND license_status='{_ISSUED_STATUS}' "
        f"AND {_window(start_date, end_date)} AND ({matches})"
    )


def calls(
    *, query: str, start_date: date, end_date: date, mode: str, limit: int, page: int = 1
) -> list[RecordCall]:
    """The starting license-event page and the count of matching events, where possible."""
    if not 1 <= limit <= 20:
        raise ValueError("limit must be between 1 and 20 for this source.")
    where = _where(query, start_date, end_date, mode)
    return [
        RecordCall(
            provider="socrata",
            capability="records.query",
            options={
                "site": SITE,
                "dataset_id": LICENSES_DATASET,
                "select": _LICENSE_SELECT,
                "where": where,
                "order": "date_issued DESC,license_id DESC",
                "limit": limit,
                "offset": (page - 1) * limit,
            },
        ),
        RecordCall(
            provider="socrata",
            capability="records.query",
            options={
                "site": SITE,
                "dataset_id": LICENSES_DATASET,
                "select": _COUNT_SELECT,
                "where": where,
                "limit": 2,
            },
        ),
    ]


def owners_call(accounts: list[str]) -> RecordCall:
    """Listed owners for one batch of account numbers, matched exactly."""
    listed = ",".join(f"'{_soql_text(account)}'" for account in sorted(accounts))
    return RecordCall(
        provider="socrata",
        capability="records.query",
        options={
            "site": SITE,
            "dataset_id": OWNERS_DATASET,
            "select": _OWNER_SELECT,
            "where": f"account_number in ({listed})",
            "order": "account_number,:id",
            "limit": OWNER_BATCH,
        },
    )


def _count(values: list[Pick]) -> int | None:
    for pick in values:
        value = pick.record.facts.get("events")
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _contact_name(owner_pick: Pick) -> tuple[str, str] | None:
    """The exact listed owner name and the field it was read from."""
    listed = _text(owner_pick.record.facts.get("owner_name"))
    if listed is not None:
        return listed, "facts.owner_name"
    composed = _text(owner_pick.record.facts.get("contact_name"))
    if composed is not None:
        return composed, "facts.contact_name"
    return None


async def rows(run: TableRun[WorkflowReport], groups: list[list[Pick]]) -> list[Row]:
    """One row per distinct license event, with this page's listed owners."""
    events: dict[str, Pick] = {}
    for pick in groups[0]:
        license_id = pick.record.facts.get("license_id")
        if not isinstance(license_id, str) or not license_id:
            run.note("Excluded a license record without a license ID.", incomplete=True)
            continue
        kept = events.get(license_id)
        if kept is not None:
            if kept.record != pick.record:
                run.note("The publisher returned two rows for one license ID.", incomplete=True)
            continue
        events[license_id] = pick

    total = _count(groups[1])
    if total is not None:
        run.report.coverage.total = total
    if not events:
        if not (run.report.sources and run.report.sources[0].error):
            if total is None:
                run.note(
                    "The event count lookup failed; an empty page is not evidence that "
                    "no license events exist.",
                    incomplete=True,
                )
            else:
                run.note(
                    f"The publisher counts {total} matching events, but this page returned none."
                )
        return []

    accounts: dict[str, str] = {}
    for pick in events.values():
        license_id = str(pick.record.facts["license_id"])
        account = pick.record.facts.get("account_number")
        if isinstance(account, str) and re.fullmatch(r"[0-9]+", account):
            accounts[license_id] = account
        else:
            run.note(
                "Excluded a license event whose account number is not a publisher account ID.",
                incomplete=True,
            )

    # A page of at most 20 licenses fits one owner query.
    by_account: dict[str, list[Pick]] = {}
    owners_ok = False
    listed = sorted(set(accounts.values()))
    if not listed:
        run.note("No license event on this page has a readable account number.", incomplete=True)
    elif run.remaining > 0:
        owners = await run.read(owners_call(listed), OWNER_ROWS, columns=OWNER_COLUMNS)
        last = run.report.sources[-1]
        owners_ok = not (last.error or last.incomplete or last.next_call)
        if not owners_ok:
            run.note("Could not read every listed owner for this page.", incomplete=True)
        for pick in owners:
            account = pick.record.facts.get("account_number")
            if not isinstance(account, str) or account not in listed:
                run.note(
                    "Excluded an owner record whose account number did not match this page.",
                    incomplete=True,
                )
                owners_ok = False
                continue
            by_account.setdefault(account, []).append(pick)
    else:
        run.note("The call budget was reached before this page's listed owners.", incomplete=True)

    rows: list[Row] = []
    unchecked: set[str] = set()
    verified = 0
    for pick in events.values():
        lead = pick.row()
        license_id = str(pick.record.facts["license_id"])
        lead.key = f"{KEY_PREFIX}:{license_id}"
        dba = _text(pick.record.facts.get("doing_business_as_name"))
        legal = _text(pick.record.facts.get("legal_name"))
        if dba is not None or legal is not None:
            primary = dba if dba is not None else legal
            assert primary is not None
            lead.fields["title"] = Fact(
                value=primary,
                source=pick.source,
                record_id=pick.record.id,
                path="facts.doing_business_as_name" if primary == dba else "facts.legal_name",
            )
        if (event_date := _text(pick.record.facts.get("date_issued"))) is not None:
            lead.fields["event_date"] = Fact(
                value=event_date,
                source=pick.source,
                record_id=pick.record.id,
                path="facts.date_issued",
            )
        account = accounts.get(license_id)
        owner_picks = by_account.get(account, []) if account is not None else []
        if account is None:
            lead.gaps["owners"] = (
                "This license record has no readable publisher account number, so its "
                "listed owners could not be looked up."
            )
            unchecked.add(lead.key)
        elif not owners_ok:
            lead.gaps["owners"] = "Could not check this license's listed owners."
            unchecked.add(lead.key)
        elif not owner_picks:
            lead.gaps["owners"] = (
                "The owners dataset lists no readable owner name for this account."
            )
        # The city can hold one owner of an account in two rows. That is one listing.
        seen_owners: set[tuple[str, str, str]] = set()
        contacts = 0
        for owner_pick in owner_picks:
            named = _contact_name(owner_pick)
            if named is None:
                continue
            name_value, name_path = named
            role = _text(owner_pick.record.facts.get("owner_title"))
            suffix = _text(owner_pick.record.facts.get("owner_name_suffix"))
            entry = (name_value, role or "", suffix or "")
            if entry in seen_owners:
                run.note("The publisher listed the same owner more than once.")
                continue
            seen_owners.add(entry)
            contacts += 1
            lead.fields[f"contact.{contacts}.name"] = Fact(
                value=name_value,
                source=owner_pick.source,
                record_id=owner_pick.record.id,
                path=name_path,
            )
            account_key = f"contact.{contacts}.account_number"
            lead.fields[account_key] = owner_pick.row().fields["account_number"]
            lead.links[f"contact.{contacts}.listing"] = Link(
                status="match",
                reason="The city lists this principal on the same business account as the license.",
                fields=["account_number", account_key, f"contact.{contacts}.name"],
            )
            if role is not None:
                lead.fields[f"contact.{contacts}.roles"] = Fact(
                    value=role,
                    source=owner_pick.source,
                    record_id=owner_pick.record.id,
                    path="facts.owner_title",
                )
        if not contacts and "owners" not in lead.gaps:
            lead.gaps["owners"] = "The owner records have no readable name for this account."
        if contacts and owners_ok:
            verified += 1
        rows.append(lead)

    run.report.coverage.investigations["owners"] = Investigation(
        universe="License events on this page",
        considered=len(events),
        checked=len(events) - len(unchecked),
        verified=verified,
        unchecked_keys=sorted(unchecked) or None,
    )
    return rows
