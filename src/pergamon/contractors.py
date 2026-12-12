"""Trace operators from in-term municipal licenses to dated awards and open roles."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import NamedTuple

from pergamon.federal import federal, requested
from pergamon.intents import call
from pergamon.intents.contractors import (
    ACTIVITIES,
    CITY,
    CONTRACTS,
    COUNTS,
    CURRENT,
    LICENSE,
    LicenseCohort,
    city_query,
)
from pergamon.providers.careers import NOTICES, SITES, CareerSite, NoticeSite
from pergamon.providers.opendata import SocrataAdapter
from pergamon.questions import Fact, Investigation, Link, Row
from pergamon.resolution import EntityInput, Resolution, compare
from pergamon.run import Pick, Run

VENDOR = ("vendor_id", "vendor_name", "address_1", "city", "state", "zip")
ORDER = ("purchase_order_contract_number", "approval_date", "contract_type")
EMPLOYER = ("organization", "business_street", "business_city", "business_postal_code")
SITE_FIELDS = (
    "license_id",
    "license_number",
    "account_number",
    "site_number",
    "legal_name",
    "address",
    "city",
    "state",
    "zip_code",
    "license_start_date",
    "expiration_date",
    "license_status",
)


class Operator(NamedTuple):
    license: Pick
    row: Row


def _value(p: Pick, name: str) -> str:
    value = p.record.facts.get(name)
    return value.strip() if isinstance(value, str) else ""


def _fields(pick: Pick, names: tuple[str, ...], prefix: str = "") -> dict[str, Fact]:
    return {prefix + k: pick.fact(f"facts.{k}") for k in names if _value(pick, k)}


def _current(pick: Pick, day: date, local: bool) -> bool:
    if not all(
        _value(pick, k) for k in ("account_number", "legal_name", "license_id", "site_number")
    ):
        return False
    if local and (_value(pick, "city").upper(), _value(pick, "state")) != ("CHICAGO", "IL"):
        return False
    try:
        start = date.fromisoformat(_value(pick, "license_start_date")[:10])
        end = date.fromisoformat(_value(pick, "expiration_date")[:10])
    except ValueError:
        return False
    return _value(pick, "license_status") == "AAI" and start <= day <= end


def _active(pick: Pick, code: str, day: date, local: bool) -> bool:
    def has(key: str, token: str) -> bool:
        return token.casefold() in {x.strip().casefold() for x in _value(pick, key).split("|")}

    return (
        _current(pick, day, local)
        and has("business_activity_id", code)
        and has("business_activity", ACTIVITIES[code])
    )


async def _licenses(run: Run, route: LicenseCohort) -> list[Operator]:
    calls = route.calls
    limit = run.request.limit or 200
    rows = await run.read(calls[0], limit, columns=LICENSE)
    if not rows and route.alternatives and run.remaining:
        calls = route.alternatives
        rows = await run.read(calls[0], limit, columns=LICENSE)
        run.note("Current Active returned no usable rows. Examined the City's license history.")
    coverage = run.report.coverage
    counts = await run.read(calls[1], 1, columns=COUNTS)
    grouped: dict[str, list[Pick]] = defaultdict(list)
    seen: set[str] = set()
    for p in rows:
        identifier = _value(p, "license_id")
        if identifier in seen or not _active(p, route.activity, route.as_of, route.local_only):
            run.note("Excluded duplicate or inconsistent license rows.", incomplete=True)
            continue
        seen.add(identifier)
        grouped[_value(p, "account_number")].append(p)
    if counts:
        values = [_value(counts[0], k) for k in COUNTS]
        if all(v.isdecimal() for v in values):
            total, coverage.total = map(int, values)
            coverage.exhaustive = (len(seen), len(grouped)) == (total, coverage.total)
    if not coverage.exhaustive:
        run.note(
            "Could not reconcile all license and operator counts. This is a partial cohort.",
            incomplete=True,
        )
    run.note(
        f"{len(seen)} in-term license records. A City account can have several sites. "
        "This register does not establish complete market coverage."
    )
    operators = []
    for account, items in grouped.items():
        first = items[0]
        row = Row(key=f"chicago:account:{account}", fields=_fields(first, LICENSE))
        for i, extra in enumerate(items[1:], start=2):
            row.fields.update(_fields(extra, LICENSE, f"license_{i}_"))
            if _value(extra, "legal_name").casefold() != _value(first, "legal_name").casefold():
                row.conflicts.setdefault("legal_name", [row.fields["legal_name"]]).append(
                    extra.fact("facts.legal_name")
                )
        operators.append(Operator(first, row))
    return operators


def _operator(pick: Pick) -> EntityInput:
    street = _value(pick, "address")
    # Chicago appends the floor and suite after the street suffix without a marker.
    street = re.sub(
        r"(?i)\b(AVE|BLVD|DR|ST|RD|PL|CT|PKWY|LN|WAY|HWY) "
        r"(\d+(?:ST|ND|RD|TH)?(?: [A-Z])?|FIRST|SECOND|THIRD)$",
        r"\1 UNIT \2",
        street,
    )
    city, state, postal = [_value(pick, k) for k in ("city", "state", "zip_code")]
    return EntityInput(
        name=_value(pick, "legal_name"),
        address=f"{street}, {city}, {state} {postal}",
        identifiers={"chicago_account": _value(pick, "account_number")},
    )


def _vendor(p: Pick) -> EntityInput:
    _, name, street, city, state, postal = [_value(p, k) for k in VENDOR]
    return EntityInput(name=name, address=f"{street}, {city}, {state} {postal}")


def _prefix(name: str) -> str:
    # Publisher search only. Never equate a pattern match with an identity.
    tokens = re.findall("[A-Z0-9]+", name.upper())
    while len(tokens) > 1 and tokens[-1] in {
        "INC",
        "LLC",
        "LTD",
        "CORP",
        "CO",
        "COMPANY",
        "INCORPORATED",
        "CORPORATION",
    }:
        tokens.pop()
    return "%".join(tokens)[:22]


def _link(op: Operator, key: str, result: Resolution, other: dict[str, Fact]) -> None:
    op.row.fields.update(other)
    op.row.links[key] = Link(
        status=result.status,
        reason=result.reason,
        fields=[
            k for k in ("legal_name", "address", "city", "state", "zip_code") if k in op.row.fields
        ]
        + list(other),
    )


async def _award(run: Run, op: Operator, candidate: Pick, vendor_id: str) -> bool:
    if not re.fullmatch(r"[a-zA-Z0-9-]+", vendor_id):
        return False
    query = city_query(
        CONTRACTS,
        ":id as id," + ",".join((*VENDOR, *ORDER)),
        f"vendor_id='{vendor_id}' AND approval_date IS NOT NULL",
        "approval_date DESC,purchase_order_contract_number",
    )
    for proof in await run.read(query, 20, columns=VENDOR + ORDER):
        if any(_value(proof, k) != _value(candidate, k) for k in VENDOR):
            continue
        decision = compare(_operator(op.license), _vendor(proof))
        if decision.status != "match" or not _value(proof, ORDER[0]) or not _value(proof, ORDER[1]):
            continue
        _link(op, "government_contract", decision, _fields(proof, VENDOR, "contract_"))
        op.row.fields["government_contract"] = proof.fact("facts." + ORDER[0]).model_copy(
            update={"confidence": "corroborated"}
        )
        op.row.fields.update(_fields(proof, ORDER[1:]))
        return True
    return False


async def _contracts(run: Run, ops: list[Operator], reserve: int) -> set[str]:
    checked: set[str] = set()
    step = Investigation(
        universe="City of Chicago contract vendor search by legal-name prefix. One dated "
        "purchase order or contract per confirmed operator, including historical awards.",
        considered=len(ops),
        checked=0,
        verified=0,
    )
    run.report.coverage.investigations["government_contract"] = step
    run.note(
        "Municipal search covers City of Chicago purchases. Name changes and different addresses "
        "may prevent a match. An approval does not establish current work or payment."
    )
    prefixes = [_prefix(_value(op.license, "legal_name")) for op in ops]
    reason = "No confirmed municipal contract in the checked records."
    for op in ops:
        op.row.gaps["government_contract"] = "Vendor check incomplete or unavailable."
    for start in range(0, len(ops), 50):
        group = ops[start : start + 50]
        patterns = prefixes[start : start + 50]
        terms = sorted({f"upper(vendor_name) like '{p}%'" for p in patterns if p})
        if not terms or not run.remaining:
            continue
        query = city_query(
            CONTRACTS, "distinct " + ",".join(VENDOR), " OR ".join(terms), ",".join(VENDOR)
        )
        candidates = await run.read(query, 60, columns=VENDOR)
        last = run.report.sources[-1]
        if last.status == "error" or last.next_call:
            run.note("The vendor search had an incomplete page.", incomplete=True)
            continue
        for op, prefix in zip(group, patterns, strict=True):
            if not prefix or op.row.conflicts:
                continue
            step.checked += 1
            checked.add(_value(op.license, "account_number"))
            op.row.gaps["government_contract"] = reason
            company = _operator(op.license)
            possible = [
                p
                for p in candidates
                if re.match(prefix.replace("%", ".*"), _value(p, "vendor_name").upper())
            ]
            confirmed = [p for p in possible if compare(company, _vendor(p)).status == "match"]
            if len(confirmed) == 1:
                if run.remaining <= reserve:
                    # Hiring is checked after this step; keep a call for it.
                    op.row.gaps["government_contract"] = (
                        "Municipal award lookup skipped to keep call budget for employer pages."
                    )
                    run.note(
                        "Kept call budget for employer pages before every municipal award "
                        "lookup ran.",
                        incomplete=True,
                    )
                elif await _award(run, op, confirmed[0], _value(confirmed[0], "vendor_id")):
                    step.verified += 1
                    del op.row.gaps["government_contract"]
            elif len(possible) == 1 and not confirmed:
                p = possible[0]
                result = compare(company, _vendor(p))
                op.row.gaps["government_contract"] = "Unconfirmed vendor. " + result.reason
                cited = _fields(p, VENDOR, "candidate_")
                unique = sum(r.id == p.record.id for r in run.report.sources[p.source].records) == 1
                if unique and cited:
                    for cell in cited.values():
                        cell.confidence = "candidate"
                    _link(op, "candidate_vendor", result, cited)
    step.unchecked_keys = [
        op.row.key for op in ops if _value(op.license, "account_number") not in checked
    ]
    return checked


def _office(site: CareerSite) -> EntityInput:
    return EntityInput(name=site.name, address=f"{site.street}, {site.city}, {site.postal_code}")


def _same_legal_name(left: str, right: str) -> bool:
    """Only a candidate filter. Retain corporate suffixes."""
    return re.findall(r"\w+", left.casefold()) == re.findall(r"\w+", right.casefold())


def _employer(pick: Pick, site: CareerSite) -> EntityInput:
    entity = _operator(pick)
    if site.trade_name:
        entity.name = _value(pick, "doing_business_as_name")
    return entity


def _direct_match(pick: Pick, site: CareerSite) -> bool:
    entity = _employer(pick, site)
    if site.trade_name and not _same_legal_name(entity.name, site.name):
        return False
    return compare(entity, _office(site)).status == "match"


def _jobs_reserve(ops: list[Operator]) -> int:
    cost = 0
    for op in ops:
        for site in (*SITES.values(), *NOTICES.values()):
            if _direct_match(op.license, site):
                cost += 1
            elif not site.trade_name and _same_legal_name(
                _value(op.license, "legal_name"), site.name
            ):
                cost += 2
    return max(1, cost)


async def _office_license(run: Run, op: Operator, site: CareerSite, day: date) -> Pick | None:
    """An employer may list a different licensed office of the same City account."""
    if _direct_match(op.license, site):
        return op.license
    if site.trade_name:
        return None
    name = _value(op.license, "legal_name")
    if not _same_legal_name(name, site.name):
        return None
    account = _value(op.license, "account_number")
    if not re.fullmatch(r"[0-9]+", account) or run.remaining < 2:
        op.row.gaps["hiring"] = "Could not verify the employer's other office and current listings."
        return None
    call_ = city_query(
        CURRENT,
        "license_id as id," + ",".join(SITE_FIELDS),
        f"account_number='{account}' AND license_status='AAI' "
        f"AND license_start_date <= '{day}T00:00:00.000' "
        f"AND expiration_date >= '{day}T00:00:00.000'",
        "site_number,license_id",
    )
    for office in await run.read(call_, 20, columns=SITE_FIELDS):
        if (
            _current(office, day, True)
            and _value(office, "account_number") == account
            and _same_legal_name(_value(office, "legal_name"), name)
            and compare(_operator(office), _office(site)).status == "match"
        ):
            return office
    op.row.gaps["hiring"] = "Could not link the careers address to an in-term City license."
    return None


async def _jobs(run: Run, ops: list[Operator], day: date) -> None:
    visited: set[str] = set()
    step = Investigation(
        universe="Employer pages checked by name and office. Verified counts employers with roles.",
        considered=len(ops),
        checked=0,
        verified=0,
    )
    run.report.coverage.investigations["hiring"] = step
    run.note(
        "Only matched first-party careers pages were checked. Listed roles can be undated. "
        "Missing evidence cannot establish that an employer has no vacancies."
    )
    pages = {**SITES, **NOTICES}
    for op in ops:
        op.row.gaps["hiring"] = "No matching employer page in the reviewed directory."
        if op.row.conflicts:
            continue
        for key, site in pages.items():
            office = await _office_license(run, op, site, day)
            if not office:
                continue
            business = _employer(office, site)
            op.row.gaps["hiring"] = "Employer page check did not confirm a listed role."
            before = len(run.report.sources)
            lookup = (
                call("employer-pages", "hiring.notice", site=key)
                if isinstance(site, NoticeSite)
                else call("employer-pages", "jobs.list", employer=key)
            )
            roles = await run.read(lookup, 20)
            if (
                not isinstance(site, NoticeSite)
                and len(run.report.sources) > before
                and run.report.sources[-1].status != "error"
            ):
                step.checked += 1
                visited.add(op.row.key)
            for p in roles:
                name, street, city, postal = [_value(p, k) for k in EMPLOYER]
                employer = EntityInput(name=name, address=f"{street}, {city}, {postal}")
                result = compare(business, employer)
                if result.status != "match" or not p.record.title or not p.record.url:
                    continue
                if "hiring" not in op.row.fields:
                    proof = _fields(p, EMPLOYER + ("application_url", "office_url"), "employer_")
                    if isinstance(site, NoticeSite):
                        trading = _value(office, "doing_business_as_name")
                        if not _same_legal_name(trading, _value(p, "trading_name")):
                            op.row.gaps["hiring"] = "Trading name on the notice differs."
                            continue
                        proof["employer_trading_name"] = p.fact("facts.trading_name")
                        proof["registered_trade_name"] = office.fact("facts.doing_business_as_name")
                        proof["hiring_notice"] = p.fact("facts.content")
                        proof["notice_url"] = p.fact("url")
                        _link(op, "hiring_notice", result, proof)
                        visited.add(op.row.key)
                        step.checked += 1
                        op.row.gaps["hiring"] = "Undated statement only. See hiring_notice."
                        continue
                    if site.trade_name:
                        if "employer_office_url" not in proof:
                            continue
                        proof["registered_trade_name"] = office.fact("facts.doing_business_as_name")
                        result = Resolution(
                            status="match",
                            reason="Both employer pages identify the registered trading name. "
                            "The office directory matches the licensed street and ZIP. "
                            "The listing does not specify the job site.",
                        )
                    if office is not op.license:
                        proof.update(_fields(office, SITE_FIELDS, "office_"))
                        proof["operator_account"] = op.license.fact("facts.account_number")
                        result = Resolution(
                            status="match",
                            reason="The employer's legal name and street address match a second "
                            "in-term license for the same City account. The listings identify "
                            "the operator. Work location is unverified.",
                        )
                        run.note(
                            "An employer uses a second licensed address. Jobs are attributed "
                            "to the operator only, without inferring a work site."
                        )
                    _link(op, "hiring", result, proof)
                    del op.row.gaps["hiring"]
                    step.verified += 1
                n = sum(k.startswith("posting_url") for k in op.row.fields)
                suffix = f"_{n + 1}" if n else ""
                op.row.fields["hiring" + suffix] = p.fact("title").model_copy(
                    update={"confidence": "corroborated"}
                )
                op.row.fields["posting_url" + suffix] = p.fact("url")
            break
    step.unchecked_keys = [op.row.key for op in ops if op.row.key not in visited]


def followup_providers(route: LicenseCohort, question: str) -> set[str]:
    providers = set()
    if re.search(
        r"\b(hiring|jobs?|careers?|openings?|vacanc(?:y|ies)|recruiting)\b", question, re.I
    ):
        providers.add("employer-pages")
    if requested(question) and route.local_only:
        providers.add("usaspending")
    return providers


async def contractors(run: Run, route: LicenseCohort) -> list[Row]:
    adapter = run.service.registry.get("socrata")
    if not isinstance(adapter, SocrataAdapter) or adapter.publisher_origin("chicago") != CITY:
        run.note("The Chicago alias must point to the City of Chicago.", incomplete=True)
        return []
    ops = await _licenses(run, route)
    q = run.request.question
    followups = followup_providers(route, q)
    hiring = "employer-pages" in followups
    if re.search(r"\b(contracts?|awards?|procurement|vendors?|government work)\b", q, re.I):
        municipal = await _contracts(run, ops, _jobs_reserve(ops) if hiring else 0)
    else:
        municipal = set()
    if hiring:
        await _jobs(run, ops, route.as_of)
    if "usaspending" in followups:
        checked = await federal(run, ops)
        steps = run.report.coverage.investigations
        steps["municipal_awards"] = steps["government_contract"]
        for op in ops:
            row = op.row
            if "federal_award" in row.fields and "government_contract" not in row.fields:
                row.fields["government_contract"] = row.fields["federal_award"]
                row.links["government_contract"] = row.links["federal_award"]
                row.gaps["municipal_award"] = row.gaps.pop("government_contract")
        covered = municipal | checked
        steps["government_contract"] = Investigation(
            universe="Distinct operators with a dated municipal or federal award",
            considered=len(ops),
            checked=len(covered),
            unchecked_keys=[
                op.row.key for op in ops if _value(op.license, "account_number") not in covered
            ],
            verified=sum("government_contract" in op.row.fields for op in ops),
        )
    return [op.row for op in ops]
