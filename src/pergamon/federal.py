"""Add federal prime-contract corroboration to the Chicago operator workflow.

Federal awards are an addition to a confirmed municipal award and a listed role,
never a replacement: the City of Chicago evidence keeps its own fields, and a
federal award is linked only when the award's own recipient record corroborates
the legal name, street, city and ZIP, never on a name similarity.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from typing import NamedTuple, Protocol

from pergamon.intents import call
from pergamon.questions import Fact, Investigation, Link, Row
from pergamon.resolution import EntityInput, Resolution, compare
from pergamon.run import Pick, Run

# USAspending: prime contracts only, one bounded federal fiscal-year window.
AWARD_TYPES = ("A", "B", "C", "D")
START = "2007-10-01"
LOCATION = {"country": "USA", "state": "IL", "city": "CHICAGO"}
PAGE = 20  # Run caps one read at 20 rows. One page per token, never a cursor.
MAX_QUERIES = 3
MAX_DETAILS = 3

GAP = (
    "No federal prime award corroborated. USAspending checks Chicago recipients, "
    "contract award types A-D and awards from fiscal year 2008 onward only."
)
NO_NAME = (
    "The legal name carries no distinctive company or industry word, so no "
    "federal recipient search ran."
)
ACRONYM = (
    "The legal name is a short initialism that asserts an incorporated form. The "
    "suffix alone matches unrelated Chicago recipients, so no federal recipient "
    "search ran."
)
_LEGAL = frozenset(
    {
        "c",
        "co",
        "company",
        "corp",
        "corporation",
        "dba",
        "inc",
        "incorporated",
        "l",
        "lc",
        "limited",
        "llc",
        "llp",
        "lp",
        "ltd",
        "pc",
        "plc",
        "pllc",
    }
)
_GENERIC = frozenset(
    {
        # Measured on USAspending: these tokens return an over-full first page of
        # unrelated Chicago recipients, so they cannot carry a bounded query.
        "air",
        "building",
        "chicago",
        "commercial",
        "construction",
        "contracting",
        "contractors",
        "control",
        "electric",
        "energy",
        "engineering",
        "equipment",
        "residential",
        "service",
        "services",
        "supply",
        "systems",
    }
)
# Company and industry words. A name made only of personal names carries none of
# these, so it is not sent to a recipient search where a person would be a hit.
_TRADE = frozenset(
    {
        "air",
        "boiler",
        "building",
        "climate",
        "comfort",
        "commercial",
        "construction",
        "contracting",
        "contractors",
        "control",
        "cooling",
        "design",
        "development",
        "distribution",
        "duct",
        "electric",
        "electrical",
        "energy",
        "engineering",
        "enterprises",
        "equipment",
        "fabrication",
        "facility",
        "group",
        "heat",
        "heating",
        "holdings",
        "hvac",
        "industrial",
        "industries",
        "installation",
        "installations",
        "installers",
        "maintenance",
        "management",
        "manufacturing",
        "mechanical",
        "plumbing",
        "products",
        "properties",
        "refrigeration",
        "repair",
        "residential",
        "service",
        "services",
        "sheet",
        "solutions",
        "steam",
        "supply",
        "systems",
        "technologies",
        "thermal",
        "ventilation",
        "welding",
    }
)
_CONNECTORS = frozenset({"and", "at", "by", "for", "in", "of", "on", "the"})
# A form that turns one word into a registered company name rather than a person.
_INCORPORATED = frozenset({"inc", "incorporated", "corp", "corporation"})
_SUFFIXES = frozenset(
    {
        "AVE",
        "AVENUE",
        "BLVD",
        "BOULEVARD",
        "CIR",
        "CIRCLE",
        "CT",
        "COURT",
        "DR",
        "DRIVE",
        "HIGHWAY",
        "HWY",
        "LANE",
        "LN",
        "PARKWAY",
        "PKWY",
        "PL",
        "PLACE",
        "RD",
        "ROAD",
        "ST",
        "STREET",
        "TER",
        "TERRACE",
        "WAY",
    }
)
# A tail after the street suffix that is a floor or unit value, never a name.
_UNIT = re.compile(r"\d{1,4}(?:ST|ND|RD|TH)?")


class Confirmed(Protocol):
    """A license operator with its row, as produced by the contractors route."""

    @property
    def license(self) -> Pick: ...

    @property
    def row(self) -> Row: ...


class Query(NamedTuple):
    token: str
    operators: list[int]


class Candidate(NamedTuple):
    award_id: str
    record: Pick


def requested(question: str) -> bool:
    """Route to federal evidence only when the question names public contracts."""
    q = question.casefold()
    return bool(
        re.search(r"\b(?:federal|public|government)\b", q)
        and re.search(r"\b(?:contracts?|awards?|procurement)\b", q)
    )


def _value(pick: Pick, name: str) -> str:
    value = pick.record.facts.get(name)
    return value.strip() if isinstance(value, str) else ""


def _tokens(name: str) -> list[str]:
    """Trade-name tokens in order, without the legal form."""
    tokens = [
        token
        for token in re.findall(r"[A-Z0-9]+", name.upper())
        if token.lower() not in _CONNECTORS
    ]
    while len(tokens) > 1 and tokens[-1].lower() in _LEGAL:
        tokens.pop()
    return tokens


def _core(name: str) -> tuple[str, ...]:
    """Order-free trade-name core. Candidate selection only, never an identity."""
    return tuple(sorted(_tokens(name)))


def _name_query(name: str) -> str | None:
    return _classify(name)[0]


def _classify(name: str) -> tuple[str | None, str]:
    """Keep company searches narrow and never send person-only recipient names."""
    tokens = _tokens(name)
    if any(t.lower() in _TRADE for t in tokens) and any(
        t.lower() not in _GENERIC for t in tokens
    ):
        return " ".join(tokens)[:100].strip(), ""

    written = re.findall(r"[A-Z0-9]+", name.upper())
    if len(tokens) == 1 and len(written) == 2 and written[-1].lower() in _INCORPORATED:
        word = tokens[0]
        if word.isalpha() and word.lower() not in _GENERIC | _TRADE | _LEGAL:
            if len(word) < 4:
                return None, ACRONYM
            return " ".join(written)[:100], ""
    return None, NO_NAME


def _street(address: str) -> str:
    """Drop a Chicago floor and unit tail written after the street suffix.

    The City writes ``2344 W HUBBARD ST 1 1`` where the federal recipient record
    writes ``2344 W HUBBARD ST``. The floor and unit are not the street line.
    """
    tokens = address.split()
    suffixes = [i for i, t in enumerate(tokens) if t.upper().strip(".,") in _SUFFIXES]
    if not suffixes:
        return address
    last = suffixes[-1]
    tail = tokens[last + 1 :]
    if tail and len(tail) <= 3 and all(_UNIT.fullmatch(t.upper()) for t in tail):
        return " ".join(tokens[: last + 1])
    return address


def _operator(op: Confirmed) -> EntityInput:
    street = _street(_value(op.license, "address"))
    city, state, postal = [_value(op.license, k) for k in ("city", "state", "zip_code")]
    return EntityInput(
        name=_value(op.license, "legal_name"),
        address=f"{street}, {city}, {state} {postal}",
    )


def _recipient(award: Pick) -> EntityInput | None:
    name, location = _value(award, "recipient_name"), _value(award, "recipient_location")
    if not name or not location:
        return None
    return EntityInput(name=name, address=location)


def _fact(pick: Pick, path: str) -> Fact | None:
    try:
        return pick.fact(path)
    except (KeyError, ValueError):
        return None


def _link(row: Row, key: str, result: Resolution, other: dict[str, Fact]) -> None:
    row.fields.update(other)
    row.links[key] = Link(
        status=result.status,
        reason=result.reason,
        fields=[
            k for k in ("legal_name", "address", "city", "state", "zip_code") if k in row.fields
        ]
        + list(other),
    )


def _queries(names: list[str]) -> list[Query]:
    """Greedy set cover over tokens shared by several operator names.

    A name that may not be searched contributes no token, so a personal name is
    never covered by a shared search either. Indices still address ``names``.
    """
    tokens = [
        set(words) if len(words := _tokens(name)) > 1 and _name_query(name) else set()
        for name in names
    ]
    pool = Counter(token for group in tokens for token in group)
    available = sorted(
        token
        for token, count in pool.items()
        if count >= 2 and len(token) >= 3 and token.lower() not in _GENERIC
    )
    chosen: list[Query] = []
    uncovered = set(range(len(tokens)))
    while available and len(chosen) < MAX_QUERIES:
        gain, _, token = max(
            (sum(token in tokens[i] for i in uncovered), pool[token], token) for token in available
        )
        if gain < 2:
            break
        available.remove(token)
        chosen.append(Query(token, sorted(i for i in uncovered if token in tokens[i])))
        uncovered = {i for i in uncovered if token not in tokens[i]}
    return chosen


async def _page(run: Run, ops: list[Confirmed], query: Query) -> dict[int, list[Candidate]]:
    """One bounded recipient page, then an exact trade-name prefilter.

    A prefiltered name is a candidate for a detail lookup, not an identity.
    """
    search = call(
        "usaspending",
        "awards.search",
        recipient_search_text=[query.token],
        locations=[dict(LOCATION)],
        award_type_codes=list(AWARD_TYPES),
        start_date=START,
        sort="Award Amount",
        order="asc",
        limit=PAGE,
    )
    pages = await run.read_many([search], PAGE)
    if not pages:
        return {}
    if run.report.sources[-1].next_call is not None:
        run.note(
            "A federal recipient search returned more rows than the first page. "
            "Only the first page of each query was examined.",
            incomplete=True,
        )
    wanted: dict[tuple[str, ...], list[int]] = {}
    for i in query.operators:
        wanted.setdefault(_core(_value(ops[i].license, "legal_name")), []).append(i)
    found: dict[int, list[Candidate]] = {}
    for pick in pages[0]:
        key = _core(_value(pick, "recipient_name"))
        award_id = pick.record.identifiers.get("generated_internal_id")
        if key not in wanted or not award_id:
            continue
        for i in wanted[key]:
            bucket = found.setdefault(i, [])
            if all(candidate.award_id != award_id for candidate in bucket):
                bucket.append(Candidate(award_id, pick))
    return found


def _corroborate(op: Confirmed, award_id: str, record: Pick) -> bool:
    """Judge one award record against one operator; cite it only on an exact match."""
    if (
        record.record.identifiers.get("generated_internal_id") != award_id
        or not record.record.identifiers.get("recipient_uei")
        or not record.record.facts.get("start_date")
    ):
        op.row.gaps["federal_award"] = "Missing award date or unverified award or recipient ID."
        return False
    recipient = _recipient(record)
    if recipient is None:
        op.row.gaps["federal_award"] = (
            "Federal award detail has no recipient street address. " + GAP
        )
        return False
    decision = compare(_operator(op), recipient)
    if decision.status != "match":
        basis = (
            "Federal recipient rejected. "
            if decision.status == "different"
            else ("Unconfirmed federal recipient. ")
        )
        op.row.gaps["federal_award"] = basis + decision.reason
        return False
    proof = {
        name: cell
        for name, path in (
            ("federal_recipient_name", "facts.recipient_name"),
            ("federal_recipient_location", "facts.recipient_location"),
            ("federal_recipient_uei", "identifiers.recipient_uei"),
            ("federal_award_start", "facts.start_date"),
            ("federal_award_end", "facts.end_date"),
        )
        if (cell := _fact(record, path)) is not None
    }
    _link(op.row, "federal_award", decision, proof)
    for key, path in (
        ("federal_award_url", "url"),
        ("federal_awarding_agency", "facts.awarding_agency"),
        ("federal_award_amount", "facts.amount"),
        ("federal_award_currency", "facts.currency"),
    ):
        if detail := _fact(record, path):
            op.row.fields[key] = detail
    identifier = _fact(record, "identifiers.award_id") or _fact(
        record, "identifiers.generated_internal_id"
    )
    if identifier is not None:
        op.row.fields["federal_award"] = identifier.model_copy(
            update={"confidence": "corroborated"}
        )
    else:
        op.row.fields["federal_award"] = record.fact("title")
    op.row.gaps.pop("federal_award", None)
    return True


def _rejected(op: Confirmed, recipient_name: str) -> str | None:
    """A name-only verdict that is already different, with its reason.

    The award detail carries no shared identifier, and a legal-form or core
    contradiction is a ``different`` verdict before any address is consulted, so
    reading the detail would spend a bounded slot to reach the same answer.
    """
    decision = compare(
        EntityInput(name=_value(op.license, "legal_name")),
        EntityInput(name=recipient_name),
    )
    return decision.reason if decision.status == "different" else None


async def _harvest(
    run: Run,
    ops: list[Confirmed],
    step: Investigation,
    found: dict[int, list[Candidate]],
    details: int,
    cache: dict[str, Pick | None],
) -> int:
    """Read affordable candidates for detail, once per award, and judge each operator."""
    for i, candidates in found.items():
        op = ops[i]
        if "federal_award" in op.row.fields:
            continue
        # The search is a bounded page ordered by amount. Prefer a recent example
        # within that page, and still check the actual recipient on its detail record.
        for candidate in sorted(
            candidates, key=lambda c: _value(c.record, "start_date"), reverse=True
        ):
            recipient_name = _value(candidate.record, "recipient_name")
            rejection = _rejected(op, recipient_name) if recipient_name else None
            if rejection is not None:
                op.row.gaps["federal_award"] = "Federal recipient rejected. " + rejection
                continue
            if candidate.award_id in cache:
                record = cache[candidate.award_id]
                if record is None:
                    continue
            else:
                if details >= MAX_DETAILS:
                    run.note(
                        "Federal award detail budget reached. Remaining "
                        "recipients were not corroborated.",
                        incomplete=True,
                    )
                    continue
                if not run.remaining:
                    run.note(
                        "Call budget reached before every federal award detail lookup ran.",
                        incomplete=True,
                    )
                    break
                details += 1
                awards = await run.read(
                    call("usaspending", "awards.get", award_id=candidate.award_id), 1
                )
                record = awards[0] if awards else None
                cache[candidate.award_id] = record
                if record is None:
                    continue
            if _corroborate(op, candidate.award_id, record):
                step.verified += 1
                break
    return details


async def federal(run: Run, ops: Sequence[Confirmed]) -> set[str]:
    """Corroborate one federal award per operator, bounded by calls and by evidence."""
    eligible = [op for op in ops if not op.row.conflicts]
    step = Investigation(
        universe=(
            "USAspending prime contract awards to Chicago recipients from fiscal year 2008, "
            "matched to each operator by legal name, street, city and ZIP on the award record"
        ),
        considered=len(eligible),
        checked=0,
        verified=0,
    )
    run.report.coverage.investigations["federal_awards"] = step
    run.note(
        "Showing at most one confirmed federal award per operator. "
        "Recent start dates are prioritized within each page examined. "
        "The example can be historical and may concern a different line of work."
    )
    for op in eligible:
        op.row.gaps["federal_award"] = GAP
    queries = _queries([_value(op.license, "legal_name") for op in eligible])
    if not queries:
        run.note(
            "No trade-name word is shared by two or more operators, so no shared "
            "federal recipient search ran."
        )
    screened: set[str] = set()
    attempted: set[str] = set()
    cache: dict[str, Pick | None] = {}
    searches = 0
    details = 0
    examined = 0
    for query in queries:
        if not run.remaining:
            run.note("Call budget reached before every federal search ran.", incomplete=True)
            break
        found = await _page(run, eligible, query)
        searches += 1
        attempted.add(query.token.casefold())
        source = run.report.sources[-1]
        examined += len(source.records)
        if source.status == "error":
            continue
        screened.update(_value(eligible[i].license, "account_number") for i in query.operators)
        details = await _harvest(run, eligible, step, found, details, cache)
    # A shared token does not cover every name. One distinctive company-name
    # recipient text per uncovered name spends the budget the caller already set.
    pending: list[tuple[str, list[int]]] = []
    grouped: dict[tuple[str, ...], int] = {}
    for i, op in enumerate(eligible):
        account = _value(op.license, "account_number")
        if account in screened or "federal_award" in op.row.fields:
            continue
        name = _value(op.license, "legal_name")
        text, refused = _classify(name)
        if text is None:
            op.row.gaps["federal_award"] = refused
            continue
        if text.casefold() in attempted:
            continue
        key = _core(name)
        if key in grouped:
            pending[grouped[key]][1].append(i)
        else:
            grouped[key] = len(pending)
            pending.append((text, [i]))
    for text, indices in pending:
        if not run.remaining:
            run.note("Call budget reached before every federal search ran.", incomplete=True)
            break
        found = await _page(run, eligible, Query(text, indices))
        searches += 1
        attempted.add(text.casefold())
        source = run.report.sources[-1]
        examined += len(source.records)
        if source.status == "error":
            continue
        screened.update(_value(eligible[i].license, "account_number") for i in indices)
        details = await _harvest(run, eligible, step, found, details, cache)
    step.checked = len(screened)
    step.unchecked_keys = [
        op.row.key for op in eligible if _value(op.license, "account_number") not in screened
    ]
    for op in eligible:
        if (
            _value(op.license, "account_number") not in screened
            and op.row.gaps.get("federal_award") == GAP
        ):
            op.row.gaps["federal_award"] = (
                "This name was not covered by a successful federal search."
            )
    run.note(
        f"Examined {searches} recipient searches, {examined} recipient "
        f"rows examined, {details} award detail lookups. Sub-awards, grants and recipients "
        "outside Chicago were not checked. This is not complete federal coverage.",
        incomplete=True,
    )

    return screened
