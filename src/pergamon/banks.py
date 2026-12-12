"""Bind a named bank to one FDIC institution, then read its cited record.

The interpreter only knows the name, the geography the question attaches to the
head office or to a branch, and the report date.  Selection against the real
publisher's rows happens here, after the search, so a near-name result is never
presented as the subject.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Literal

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.questions import Fact, Row
from pergamon.run import Pick, Run

STATE_TEXT = (
    "AL=alabama,AK=alaska,AZ=arizona,AR=arkansas,CA=california,CO=colorado,CT=connecticut,"
    "DE=delaware,FL=florida,GA=georgia,HI=hawaii,ID=idaho,IL=illinois,IN=indiana,IA=iowa,"
    "KS=kansas,KY=kentucky,LA=louisiana,ME=maine,MD=maryland,MA=massachusetts,MI=michigan,"
    "MN=minnesota,MS=mississippi,MO=missouri,MT=montana,NE=nebraska,NV=nevada,"
    "NH=new hampshire,NJ=new jersey,NM=new mexico,NY=new york,NC=north carolina,"
    "ND=north dakota,OH=ohio,OK=oklahoma,OR=oregon,PA=pennsylvania,RI=rhode island,"
    "SC=south carolina,SD=south dakota,TN=tennessee,TX=texas,UT=utah,VT=vermont,"
    "VA=virginia,WA=washington,WV=west virginia,WI=wisconsin,WY=wyoming,"
    "DC=district of columbia"
)
US_STATES = {name: code for code, name in (part.split("=") for part in STATE_TEXT.split(","))}
STATE_CODES = frozenset(US_STATES.values())
_STATE_NAMES = sorted(US_STATES, key=len, reverse=True)

# Words a publisher appends to a registered bank name without changing the entity.
_SUFFIX = frozenset(
    "bank banks trust company co corporation corp inc incorporated national holding "
    "holdings group financial n.a. na the of and &".split()
)
Confidence = Literal["direct", "candidate"]


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _state_code(value: str) -> str | None:
    key = value.strip(" ,.;:?").casefold()
    if key in {"d.c.", "dc"}:
        return "DC"
    if key in US_STATES:
        return US_STATES[key]
    upper = key.upper()
    return upper if upper in STATE_CODES else None


def matches_name(title: str, subject: str) -> bool:
    """True only when the publisher title is the subject or adds a corporate suffix."""
    title_tokens, subject_tokens = normalized(title).split(), normalized(subject).split()
    if not subject_tokens:
        return False
    if title_tokens == subject_tokens:
        return True
    return (
        title_tokens[: len(subject_tokens)] == subject_tokens
        and len(title_tokens) > len(subject_tokens)
        and all(word in _SUFFIX for word in title_tokens[len(subject_tokens) :])
    )


def _headquarters(facts: Mapping[str, JsonValue]) -> tuple[str | None, str | None]:
    value = facts.get("headquarters")
    if not isinstance(value, str):
        return None, None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    city = parts[0] if parts else None
    state = _state_code(parts[-1]) if len(parts) > 1 else None
    return city, state


def _leading_place(text: str) -> tuple[str | None, str | None]:
    """Parse the place at the start of text: 'Attica, Ohio', 'Pine Bluff', 'Tempe, AZ'."""
    raw = re.split(r"[.;?!]", text, maxsplit=1)[0].strip(" ,")
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts or not parts[0][:1].isupper():
        return None, None
    if len(parts) == 1 and raw.casefold() in US_STATES:
        return None, US_STATES[raw.casefold()]
    city = parts[0]
    state = _state_code(parts[-1]) if len(parts) > 1 else None
    if state is None:
        lowered = raw.casefold()
        for name in _STATE_NAMES:
            if lowered.endswith(" " + name):
                state = US_STATES[name]
                city = raw[: -len(name) - 1].strip(" ,")
                break
    if not city or len(city.split()) > 4 or not city[:1].isupper():
        return None, state
    return city, state


_HQ_ANCHOR = re.compile(r"\b(?:headquartered|based)\s+(?:in|at)\s+", re.I)
_BRANCH_ANCHOR = re.compile(
    r"\bbranch(?:es)?(?:\s+office(?:s)?)?\b[^.;?!]{0,60}?\b(?:in|at|near)\s+", re.I
)


def _anchored_place(question: str, anchor: re.Pattern[str]) -> tuple[str | None, str | None]:
    match = anchor.search(question)
    if match is None:
        return None, None
    return _leading_place(question[match.end() :][:70])


def bank_geography(
    question: str, subject: str | None
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (head-office city, head-office state, branch city, branch state).

    Place names inside the bank's own name are not geography, and a place attached
    to a branch is never used to filter the institution's head office.
    """
    head_city, head_state = _anchored_place(question, _HQ_ANCHOR)
    branch_city, branch_state = _anchored_place(question, _BRANCH_ANCHOR)
    branch_zone = len(question)
    if branch := _BRANCH_ANCHOR.search(question):
        branch_zone = branch.start()
    inside = " " + normalized(subject or "") + " "
    if head_state is None:
        for name in _STATE_NAMES:
            if " " + name + " " in inside:
                continue
            qualifier = re.search(rf"\b{re.escape(name)}\s+banks?\b", question, re.I)
            if qualifier:
                head_state = US_STATES[name]
                break
            located = re.search(rf"\bin\s+{re.escape(name)}\b", question, re.I)
            if located and located.start() < branch_zone:
                head_state = US_STATES[name]
                break
    if head_state is None:
        for match in re.finditer(r"\bin\s+([A-Z]{2})\b", question):
            if match[1] in STATE_CODES:
                head_state = match[1]
                break
        else:
            for match in re.finditer(r"\b([A-Z]{2})\s+banks?\b", question):
                if match[1] in STATE_CODES:
                    head_state = match[1]
                    break
    return head_city, head_state, branch_city, branch_state


class BankQuery(Route):
    """One named bank, with the geography and report the question attached to it."""

    wants: Literal["institution", "financials", "branches"] = "institution"
    head_city: str | None = None
    head_state: str | None = None
    branch_city: str | None = None
    branch_state: str | None = None
    report_date: date | None = None
    metric: str | None = None
    rssd: bool = False


def _cert(pick: Pick) -> int | None:
    value = pick.record.identifiers.get("fdic_cert")
    return int(value) if value and value.isdigit() else None


def _select_institution(picks: list[Pick], route: BankQuery) -> tuple[list[Pick], str | None]:
    subject = route.subject or ""
    named = [pick for pick in picks if matches_name(pick.record.title, subject)]
    if not named:
        return [], "No returned institution name matched the requested bank."
    if route.head_city or route.head_state:
        kept: list[Pick] = []
        for pick in named:
            city, state = _headquarters(pick.record.facts)
            if route.head_city and normalized(city or "") != normalized(route.head_city):
                continue
            if route.head_state and state != route.head_state:
                continue
            kept.append(pick)
        if not kept:
            return [], "No matching institution had the requested head-office location."
        named = kept
    if len(named) > 1:
        return named, "More than one institution matches this name and location."
    return named, None


def _fact(pick: Pick, path: str, confidence: Confidence = "direct") -> Fact:
    fact = pick.fact(path)
    fact.confidence = confidence
    return fact


def _institution_row(
    pick: Pick, route: BankQuery, *, confidence: Confidence = "direct", gap: str | None = None
) -> Row:
    fields = {
        "name": _fact(pick, "title", confidence),
        "certificate_number": _fact(pick, "identifiers.fdic_cert", confidence),
    }
    if pick.record.facts.get("headquarters"):
        fields["headquarters"] = _fact(pick, "facts.headquarters", confidence)
    if route.rssd:
        if pick.record.identifiers.get("fdic_rssd_id"):
            fields["federal_reserve_rssd_id"] = _fact(pick, "identifiers.fdic_rssd_id", confidence)
        if pick.record.identifiers.get("fdic_holding_company_rssd_id"):
            fields["holding_company_rssd_id"] = _fact(
                pick, "identifiers.fdic_holding_company_rssd_id", confidence
            )
    if pick.record.url:
        fields["record_url"] = _fact(pick, "url", confidence)
    row = Row(key=pick.record.id, fields=fields)
    if route.rssd and "federal_reserve_rssd_id" not in fields:
        row.gaps["federal_reserve_rssd_id"] = "The bank RSSD was not published."
    if gap:
        row.gaps["selection"] = gap
    return row


def _address_parts(address: str) -> tuple[str | None, str | None]:
    parts = [part.strip() for part in address.split(",") if part.strip()]
    for index in range(len(parts) - 1, 0, -1):
        state = _state_code(parts[index])
        if state is not None:
            return parts[index - 1], state
    return None, None


def _branch_matches(pick: Pick, route: BankQuery) -> bool:
    address = pick.record.facts.get("address")
    if not isinstance(address, str):
        return False
    city, state = _address_parts(address)
    if route.branch_city and normalized(city or "") != normalized(route.branch_city):
        return False
    if route.branch_state and state != route.branch_state:
        return False
    return True


def _branch_row(pick: Pick) -> Row:
    fields = {
        "name": pick.fact("title"),
        "address": pick.fact("facts.address"),
        "certificate_number": pick.fact("identifiers.fdic_cert"),
    }
    if pick.record.identifiers.get("office_id"):
        fields["office_id"] = pick.fact("identifiers.office_id")
    place_type = pick.record.facts.get("place_type")
    if isinstance(place_type, str):
        fields["place_type"] = pick.fact("facts.place_type")
    return Row(key=pick.record.id, fields=fields)


async def collect(run: Run, route: Route) -> list[Row]:
    """Resolve one named bank and return rows cited from the publisher's records."""
    if not isinstance(route, BankQuery):
        raise TypeError("collect() needs a BankQuery")
    if not route.calls:
        return []
    picks = await run.read(route.calls[0], 20)
    if not picks:
        run.note(f"No active FDIC institution matched {route.subject or 'the requested name'}.")
        return []
    named, problem = _select_institution(picks, route)
    if problem and not named:
        run.note(problem)
        return []
    if problem:
        run.note(problem, incomplete=True)
        return [_institution_row(pick, route, confidence="candidate") for pick in named]
    chosen = named[0]
    cert = _cert(chosen)
    if cert is None:
        run.note("The selected institution did not publish a certificate number.", incomplete=True)
        return []
    detail = await run.read(call("fdic-banks", "institutions.get", cert=cert), 1)
    institution = detail[0] if detail else chosen
    if not detail:
        run.note("The institution detail record was unavailable; the search row is cited.")
    identity = _institution_row(institution, route)

    if route.wants == "branches":
        branches = await run.read(call("fdic-banks", "locations.search", cert=cert, limit=100), 50)
        selected = [pick for pick in branches if _branch_matches(pick, route)]
        if not selected:
            where = ", ".join(part for part in (route.branch_city, route.branch_state) if part)
            run.note(
                f"FDIC listed no office for {institution.record.title}"
                + (f" in {where}" if where else "")
                + ".",
                incomplete=True,
            )
            gap = "No listed office matched the requested branch location."
            return [_institution_row(institution, route, gap=gap)]
        source = run.report.sources[-1]
        if source.next_call is not None:
            run.note("The office list covers a bounded window.", incomplete=True)
        if route.branch_city is None and len(selected) > 1:
            run.note("Several offices are listed for this institution.", incomplete=True)
        return [_branch_row(pick) for pick in selected]

    if route.wants == "financials":
        if route.report_date is None:
            run.note("No quarter-end report date was selected.", incomplete=True)
            return [_institution_row(institution, route, gap="No report date.")]
        report = await run.read(
            call(
                "fdic-banks",
                "financials.get",
                cert=cert,
                report_date=route.report_date.isoformat(),
            ),
            10,
        )
        wanted = [
            pick
            for pick in report
            if route.metric is None
            or str(pick.record.facts.get("metric", "")).startswith(route.metric)
        ]
        if not wanted:
            run.note(
                f"No FDIC financial record reported {route.metric or 'these items'} for "
                f"certificate {cert} on {route.report_date.isoformat()}.",
                incomplete=True,
            )
            return [
                _institution_row(
                    institution, route, gap="The requested report item was not published."
                )
            ]
        rows: list[Row] = []
        for pick in wanted:
            metric = str(pick.record.facts.get("metric"))
            fields = {
                "certificate_number": pick.fact("identifiers.fdic_cert"),
                "metric": pick.fact("facts.metric"),
                metric: pick.fact("facts.value"),
                "unit": pick.fact("facts.unit"),
                "observed_at": pick.fact("facts.observed_at"),
            }
            rows.append(Row(key=pick.record.id, fields=fields))
        return rows

    return [identity]
