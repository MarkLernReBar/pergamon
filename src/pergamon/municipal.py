"""Read the New York City licensed-business register and check follow-up evidence.

The register is the Department of Consumer and Worker Protection issued-license
dataset on the City's open-data portal. A question reads one bounded window of
in-term licenses for one trade, with the register's own counts as the stated
denominator. Federal awards are checked only where a recipient record can confirm
the license holder. Municipal procurement and hiring have no matching source here,
so they are reported as unchecked for every returned operator and never as empty.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import NamedTuple

from pergamon.federal import NEW_YORK, federal, requested
from pergamon.intents.contractors import (
    COUNTS,
    IN_TERM,
    NYC,
    NYC_ACTIVE,
    NYC_COLUMNS,
    NYC_SITE,
    LicenseCohort,
)
from pergamon.providers.opendata import SocrataAdapter
from pergamon.questions import Fact, Investigation, Row
from pergamon.run import Pick, Run

HIRING = r"\b(hiring|jobs?|careers?|openings?|vacanc(?:y|ies)|recruiting)\b"
AWARDS = r"\b(contracts?|awards?|procurement|vendors?|government work)\b"
HIRING_GAP = "No reviewed first-party careers directory covers New York operators."
MUNICIPAL_GAP = "New York City procurement records are not searched for this question."


class Operator(NamedTuple):
    license: Pick
    row: Row


def value(pick: Pick, name: str) -> str:
    cell = pick.record.facts.get(name)
    return cell.strip() if isinstance(cell, str) else ""


def fields(pick: Pick, names: tuple[str, ...], prefix: str = "") -> dict[str, Fact]:
    return {prefix + name: pick.fact(f"facts.{name}") for name in names if value(pick, name)}


def _in_term(pick: Pick, route: LicenseCohort) -> bool:
    """Judge the publisher's row against the filter the question requested."""
    if not all(value(pick, k) for k in ("account_number", "legal_name", "license_number")):
        return False
    if value(pick, "business_category") != route.activity:
        return False
    if value(pick, "license_status") not in IN_TERM:
        return False
    if route.boroughs and value(pick, "address_borough") not in route.boroughs:
        return False
    try:
        end = date.fromisoformat(value(pick, "expiration_date")[:10])
    except ValueError:
        return False
    return end >= route.as_of


async def _register(run: Run, route: LicenseCohort) -> list[Operator]:
    page, total_call, active_call = route.calls
    coverage = run.report.coverage
    # The denominators come first so a small call budget cannot hide the cohort size.
    counts = await run.read(total_call, 1, columns=COUNTS)
    active = await run.read(active_call, 1, columns=NYC_ACTIVE)
    rows = await run.read(page, run.request.limit or 200, columns=NYC_COLUMNS)
    grouped: dict[str, list[Pick]] = defaultdict(list)
    seen: set[str] = set()
    for pick in rows:
        license_number = value(pick, "license_number")
        if license_number in seen or not _in_term(pick, route):
            run.note("Excluded duplicate or inconsistent license rows.", incomplete=True)
            continue
        seen.add(license_number)
        grouped[value(pick, "account_number")].append(pick)
    total = operators = None
    if counts and all(value(counts[0], k).isdecimal() for k in COUNTS):
        total, operators = (int(value(counts[0], k)) for k in COUNTS)
        coverage.total = operators
        coverage.exhaustive = (len(seen), len(grouped)) == (total, operators)
    if total is None or operators is None:
        run.note(
            "Could not read the register counts. This window has no stated denominator.",
            incomplete=True,
        )
    elif not coverage.exhaustive:
        run.note(
            f"Showing {len(grouped)} of {operators} operators ({len(seen)} of {total} licenses). "
            f"Read the next window with the next_call of source {rows[-1].source if rows else 0}. "
            "The last operator shown can have further licenses in that window.",
            incomplete=True,
        )
    if active and total is not None and value(active[0], "licenses").isdecimal():
        run.note(
            f"{value(active[0], 'licenses')} of the {total} in-term licenses have publisher "
            f"status {IN_TERM[0]}. The others are {IN_TERM[1]}: renewal is open and the "
            "expiration date has not passed. Each row cites its own status and expiration."
        )
    run.note(
        "One DCWP business can hold several licenses. The register does not establish complete "
        "market coverage, and a license is not a reference for quality or current operation."
    )
    operators_found = []
    for account, items in grouped.items():
        first = items[0]
        row = Row(key=f"new-york:business:{account}", fields=fields(first, NYC_COLUMNS))
        for i, extra in enumerate(items[1:], start=2):
            row.fields.update(fields(extra, NYC_COLUMNS, f"license_{i}_"))
            if value(extra, "legal_name").casefold() != value(first, "legal_name").casefold():
                row.conflicts.setdefault("legal_name", [row.fields["legal_name"]]).append(
                    extra.fact("facts.legal_name")
                )
        operators_found.append(Operator(first, row))
    return operators_found


def _unchecked(
    run: Run, ops: list[Operator], key: str, gap: str, universe: str, reason: str
) -> None:
    run.report.coverage.investigations[key] = Investigation(
        universe=universe,
        considered=len(ops),
        checked=0,
        verified=0,
        unchecked_keys=[op.row.key for op in ops],
    )
    for op in ops:
        op.row.gaps[gap] = reason
    run.note(reason + " Absence of a result here says nothing about the operator.")


async def new_york(run: Run, route: LicenseCohort) -> list[Row]:
    adapter = run.service.registry.get("socrata")
    if not isinstance(adapter, SocrataAdapter) or adapter.publisher_origin(NYC_SITE) != NYC:
        run.note(
            f"The Socrata site '{NYC_SITE}' must point to {NYC}. Add it to PERGAMON_SOCRATA_SITES.",
            incomplete=True,
        )
        return []
    ops = await _register(run, route)
    question = run.request.question
    if re.search(HIRING, question, re.I):
        _unchecked(
            run,
            ops,
            "hiring",
            "hiring",
            "Employer pages checked by name and office. Verified counts employers with roles.",
            HIRING_GAP,
        )
    wants_federal = requested(question)
    if wants_federal and route.local_only:
        await federal(run, ops, NEW_YORK)
    elif wants_federal:
        _unchecked(
            run,
            ops,
            "federal_awards",
            "federal_award",
            f"USAspending prime contract awards to {NEW_YORK.recipients} from fiscal year 2008",
            "Federal awards are checked only for the five boroughs, not for other addresses.",
        )
    if re.search(AWARDS, question, re.I):
        _unchecked(
            run,
            ops,
            "municipal_awards",
            "municipal_award",
            "New York City procurement records, not wired to this question",
            MUNICIPAL_GAP,
        )
    return [op.row for op in ops]
