"""Add federal prime-contract corroboration to a municipal license operator workflow.

Federal awards are an addition to a confirmed municipal award and a listed role,
never a replacement: the city evidence keeps its own fields, and a federal award
is linked only when the award's own recipient record corroborates the legal name,
street, city and ZIP, never on a name similarity. A ``Scope`` names the recipient
geography searched and how the street line is read from the city's license record.

A recipient search reads its first page, then follows only the later pages
USAspending hands back as cursors, after every search has had its first page and
while the caller's call budget lasts. A search that stops early reports the
shortfall instead of presenting a partial page as a complete screen.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import NamedTuple, Protocol

from pergamon.intents import call
from pergamon.questions import Fact, Investigation, Link, Row
from pergamon.research import RecordCall
from pergamon.resolution import EntityInput, Resolution, compare
from pergamon.run import Pick, Run

# USAspending: prime contracts only, one bounded federal fiscal-year window.
AWARD_TYPES = ("A", "B", "C", "D")
START = "2007-10-01"
LOCATION = {"country": "USA", "state": "IL", "city": "CHICAGO"}
NEW_YORK_LOCATION = {"country": "USA", "state": "NY"}
PAGE = 20  # Run caps one read at 20 rows. A later page needs the server's own cursor.
MAX_QUERIES = 3
MAX_DETAILS = 3

NO_NAME = (
    "The legal name carries no distinctive company or industry word, so no "
    "federal recipient search ran."
)
ACRONYM = (
    "The legal name is a short initialism that asserts an incorporated form. The "
    "suffix alone matches unrelated recipients in the searched area, so no federal recipient "
    "search ran."
)
# Why a recipient search stops before its last server-returned page. Each is a
# real shortfall, so the covered names report the pages actually examined.
BUDGET = "The call budget ran out before this recipient page was read."
FAILED = "A further recipient page failed, so the rest of its result set was not examined."
LOOPED = "The publisher repeated a page cursor, so the search stopped there."
FIRST = "Call budget reached before every federal search ran."
PAGES = "Call budget reached before every federal recipient page was followed."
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
        "builders",
        "building",
        "carpentry",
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
        "remodeling",
        "renovation",
        "renovations",
        "repair",
        "restoration",
        "roofing",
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


class Scope(NamedTuple):
    """Where recipients are searched and how a license record's street line is read."""

    recipients: str
    location: dict[str, str]
    street: Callable[[Pick], str]


def _chicago_street(pick: Pick) -> str:
    return _street(_value(pick, "address"))


def _new_york_street(pick: Pick) -> str:
    parts = (_value(pick, "address_building"), _value(pick, "address_street_name"))
    return " ".join(part for part in parts if part)


CHICAGO = Scope("Chicago recipients", LOCATION, _chicago_street)
# USAspending matches a recipient city by its postal spelling, and New York City
# recipients are written under many of them. Search the state, then require the
# street, city and ZIP of the license on the award's own recipient record.
NEW_YORK = Scope("New York State recipients", NEW_YORK_LOCATION, _new_york_street)


def _area(scope: Scope) -> str:
    return scope.recipients.removesuffix(" recipients")


def _gap(scope: Scope) -> str:
    return (
        f"No federal prime award corroborated. USAspending checks {scope.recipients}, "
        "contract award types A-D and awards from fiscal year 2008 onward only."
    )


GAP = _gap(CHICAGO)


class Query(NamedTuple):
    token: str
    operators: list[int]


class Candidate(NamedTuple):
    award_id: str
    record: Pick


class ServerPage(NamedTuple):
    """One requested recipient page: whether a call ran, whether it succeeded, next cursor."""

    ran: bool
    ok: bool
    cursor: RecordCall | None
    found: dict[int, list[Candidate]]


class Tally:
    """Counters, screening credit and the cursor trail of one federal pass."""

    def __init__(self) -> None:
        self.searches = 0
        self.pages = 0
        self.details = 0
        self.examined = 0
        self.screened: set[str] = set()
        self.cursors: set[str] = set()
        self.unfollowed: dict[int, str] = {}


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
    if any(t.lower() in _TRADE for t in tokens) and any(t.lower() not in _GENERIC for t in tokens):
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


def _operator(op: Confirmed, scope: Scope = CHICAGO) -> EntityInput:
    street = scope.street(op.license)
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


def _search(query: Query, scope: Scope = CHICAGO) -> RecordCall:
    return call(
        "usaspending",
        "awards.search",
        recipient_search_text=[query.token],
        locations=[dict(scope.location)],
        award_type_codes=list(AWARD_TYPES),
        start_date=START,
        sort="Award Amount",
        order="asc",
        limit=PAGE,
    )


async def _page(
    run: Run,
    ops: list[Confirmed],
    query: Query,
    cursor: RecordCall | None = None,
    scope: Scope = CHICAGO,
) -> ServerPage:
    """One server page of one recipient search, then an exact trade-name prefilter.

    A call is issued only as the search's own first page or as the cursor the
    server itself returned. A prefiltered name is a candidate for a detail lookup,
    not an identity.
    """
    pages = await run.read_many([_search(query, scope) if cursor is None else cursor], PAGE)
    if not pages:
        return ServerPage(False, False, None, {})
    source = run.report.sources[-1]
    if source.status == "error":
        return ServerPage(True, False, None, {})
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
    return ServerPage(True, True, source.next_call, found)


def _corroborate(op: Confirmed, award_id: str, record: Pick, scope: Scope = CHICAGO) -> bool:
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
            "Federal award detail has no recipient street address. " + _gap(scope)
        )
        return False
    decision = compare(_operator(op, scope), recipient)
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
    tally: Tally,
    cache: dict[str, Pick | None],
    scope: Scope = CHICAGO,
) -> None:
    """Read affordable candidates for detail, once per award, and judge each operator."""
    for i, candidates in found.items():
        op = ops[i]
        if "federal_award" in op.row.fields:
            continue
        # Each search page is bounded and ordered by amount. Prefer a recent example
        # within the pages examined, and still check the actual recipient on its record.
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
                if tally.details >= MAX_DETAILS:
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
                tally.details += 1
                awards = await run.read(
                    call("usaspending", "awards.get", award_id=candidate.award_id), 1
                )
                record = awards[0] if awards else None
                cache[candidate.award_id] = record
                if record is None:
                    continue
            if _corroborate(op, candidate.award_id, record, scope):
                step.verified += 1
                break


async def _screen(
    run: Run,
    ops: list[Confirmed],
    step: Investigation,
    query: Query,
    cursor: RecordCall | None,
    tally: Tally,
    cache: dict[str, Pick | None],
    scope: Scope = CHICAGO,
) -> ServerPage:
    """Read one page, credit its names only on success, then judge its candidates."""
    page = await _page(run, ops, query, cursor, scope)
    if not page.ran:
        return page
    source = run.report.sources[-1]
    tally.pages += 1
    tally.cursors.add(source.call.model_dump_json())
    if cursor is None:
        tally.searches += 1
    tally.examined += len(source.records)
    if not page.ok:
        return page
    tally.screened.update(_value(ops[i].license, "account_number") for i in query.operators)
    await _harvest(run, ops, step, page.found, tally, cache, scope)
    return page


async def federal(run: Run, ops: Sequence[Confirmed], scope: Scope = CHICAGO) -> set[str]:
    """Corroborate one federal award per operator, bounded by calls and by evidence."""
    gap = _gap(scope)
    eligible = [op for op in ops if not op.row.conflicts]
    step = Investigation(
        universe=(
            f"USAspending prime contract awards to {scope.recipients} from fiscal year 2008, "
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
        "Further recipient pages are read only when USAspending returns their cursor, "
        "while the call budget lasts. "
        "The example can be historical and may concern a different line of work."
    )
    for op in eligible:
        op.row.gaps["federal_award"] = gap
    queries = _queries([_value(op.license, "legal_name") for op in eligible])
    if not queries:
        run.note(
            "No trade-name word is shared by two or more operators, so no shared "
            "federal recipient search ran."
        )
    tally = Tally()
    attempted: set[str] = set()
    cache: dict[str, Pick | None] = {}
    # A cursor is queued when the server returns it and read only after every
    # search has had its first page, so a long result set cannot starve another
    # firm's query when the caller's budget is tight.
    cursors: list[tuple[Query, RecordCall]] = []
    for query in queries:
        if not run.remaining:
            run.note(FIRST, incomplete=True)
            break
        page = await _screen(run, eligible, step, query, None, tally, cache, scope)
        if page.ran:
            attempted.add(query.token.casefold())
        if page.cursor is not None:
            cursors.append((query, page.cursor))
    # A shared token does not cover every name. One distinctive company-name
    # recipient text per uncovered name spends the budget the caller already set.
    pending: list[tuple[str, list[int]]] = []
    grouped: dict[tuple[str, ...], int] = {}
    for i, op in enumerate(eligible):
        account = _value(op.license, "account_number")
        if account in tally.screened or "federal_award" in op.row.fields:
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
            run.note(FIRST, incomplete=True)
            break
        query = Query(text, indices)
        page = await _screen(run, eligible, step, query, None, tally, cache, scope)
        if page.ran:
            attempted.add(text.casefold())
        if page.cursor is not None:
            cursors.append((query, page.cursor))
    # Follow server-returned pages in the order they were returned. A cursor is
    # requested once, only when the server returned it, and only while the call
    # budget lasts; a repeated cursor ends that search instead of looping.
    while cursors:
        query, cursor = cursors.pop(0)
        cursor_key = cursor.model_dump_json()
        if cursor_key in tally.cursors:
            for i in query.operators:
                tally.unfollowed.setdefault(i, LOOPED)
            run.note(
                "A federal page cursor was repeated; that recipient search stopped.",
                incomplete=True,
            )
            continue
        if not run.remaining:
            for pending_query, _ in [(query, cursor), *cursors]:
                for i in pending_query.operators:
                    tally.unfollowed.setdefault(i, BUDGET)
            run.note(PAGES, incomplete=True)
            break
        page = await _screen(run, eligible, step, query, cursor, tally, cache, scope)
        if page.ran and not page.ok:
            for i in query.operators:
                tally.unfollowed.setdefault(i, FAILED)
            run.note(
                "A federal recipient page failed, so that search was not followed further.",
                incomplete=True,
            )
        if page.cursor is not None:
            cursors.append((query, page.cursor))
    step.checked = len(tally.screened)
    step.unchecked_keys = [
        op.row.key for op in eligible if _value(op.license, "account_number") not in tally.screened
    ]
    for op in eligible:
        if (
            _value(op.license, "account_number") not in tally.screened
            and op.row.gaps.get("federal_award") == gap
        ):
            op.row.gaps["federal_award"] = (
                "This name was not covered by a successful federal search."
            )
    # A search that stopped before its last returned page covers fewer rows than it
    # reports. Its names stay credited as screened, because a real page did cover
    # them, and the row gap names the part of the result set that was not read.
    for i, reason in tally.unfollowed.items():
        op = eligible[i]
        if "federal_award" in op.row.fields:
            continue
        current = op.row.gaps.get("federal_award", gap)
        op.row.gaps["federal_award"] = (
            f"{current} {reason}" if current.endswith(".") else f"{current}. {reason}"
        )
    run.note(
        f"Examined {tally.searches} recipient searches over {tally.pages} recipient pages, "
        f"{tally.examined} recipient rows examined, {tally.details} award detail lookups. "
        f"Sub-awards, grants and recipients outside {_area(scope)} were not checked. "
        "This is not complete federal coverage.",
        incomplete=True,
    )

    return tally.screened
