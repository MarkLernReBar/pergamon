"""Discover a domestic registration by name and confirm it on the issuing register."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from pergamon.intents import Route, call
from pergamon.providers.uk_charities import REGISTERS, Register
from pergamon.questions import Link, Row
from pergamon.research import RecordCall
from pergamon.run import Pick, Run

# Identify a public name even when qualifiers or requested fields come first.
_WORD = r"[A-ZÀ-Ý][\w’'&-]*(?:\.[A-ZÀ-Ý]\.?)*"
_SPAN = re.compile(
    rf"(?<!\w){_WORD}(?:\s+(?:(?:of|the|de|do|da|dos|das|for|and|or|&)\s+)*{_WORD})*"
)
_PREFIX = re.compile(
    r"^(?:(?:A|An|Find|Give|Check|For|Look|Show|The|Which|What|Is|Does|Brazilian|"
    r"Brazil|England|Wales|UK|CNPJ|CNAE|Please|Tell|Identify|Verify|How|I|for|the|of)\s+)+"
)
_JURISDICTION = re.compile(
    r"\b(?:England\s+and\s+Wales|Northern\s+Ireland)\b(?!\s+(?!(?:Charity|Charities|Commission|"
    r"Register)\b)[A-ZÀ-Ý])"
)
_PARTICIPLE = re.compile(r"[A-Z][a-z]{3,}(?:ed|ing)")
_SUFFIX = re.compile(r"\s+(?:S\.?A\.?|LTDA\.?|Limitada)$", re.I)
_CONTEXT = {
    "charity commission",
    "commission for england and wales",
    "companies house",
    "england and wales",
    "the register",
    "brazil",
    "brazilian",
    "england",
    "wales",
    "register",
    "scotland",
    "scottish",
    "northern ireland",
    "united kingdom",
}


# A named Brazilian company asked about in registry terms. The LEI directory publishes the
# CNPJ the entity is registered under, so a name can be traced to its registration.
_BRAZIL = re.compile(r"\b(?:CNPJ|CNAE|Brazil|Brazilian|Brasil)\b", re.I)
_REGISTRY_TERM = re.compile(
    r"\b(?:registry|register|registered|registration|taxpayer|head[- ]?office|headquarters|"
    r"seated|legal form|municipality|incorporat\w*)\b",
    re.I,
)
# A charity's company number is a Companies House number, a field only the UK registers
# publish for a charity; a US exempt organization carries an EIN instead.
_UK_CHARITY_FIELD = re.compile(
    r"\bcompany\s+(?:registration\s+)?number\b|\bregistered\s+charity\b", re.I
)
_US_CUE = re.compile(
    r"\b(?:IRS|EIN|NTEE|United States|U\.S\.A?|USA|501\s*\(\s*c\s*\))(?!\w)", re.I
)
_RELATIONSHIP = re.compile(
    r"\b(?:subsidiar\w*|parent|owner\w*|shareholders?|officers?|directors?|employees?|"
    r"founders?|CEO)\b",
    re.I,
)


class DomesticRegister(Route):
    country: Literal["BR", "GB"]
    name: str
    question: str
    registry_region: Register | None = None


class CharityByNumber(Route):
    number: str
    question: str


def _key(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value)
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    # The possessive is grammar in a question and part of a register's printed name.
    plain = re.sub(r"['’]s\b", "", plain, flags=re.I)
    return "".join(re.findall(r"\w+", plain.casefold().removeprefix("the ")))


def _opens_sentence(text: str, match: re.Match[str]) -> bool:
    return match.start() == 0 or text[: match.start()].endswith(".|")


def _subject(text: str, brazil: bool) -> str | None:
    names: list[str] = []
    text = re.sub(r"\.\s+(?=[A-Z][a-z])", ".|", text)
    text = re.sub(r"\b(?:UK|CNPJ|CNAE)\b", " ", text)
    # The jurisdiction of a register is not a second name, but "England and Wales Cricket
    # Board" is a name, so only drop it when a register word or lowercase text follows.
    text = re.sub(r"^Looking at\s+", "", text, flags=re.I)
    text = _JURISDICTION.sub(" ", text)
    for match in _SPAN.finditer(text):
        phrase = re.sub(r"['’]s$", "", match[0])
        if _opens_sentence(text, match) and _PARTICIPLE.fullmatch(phrase):
            # "Registered in England and Wales as a charity, the X ...": the capital is
            # sentence case on a participle, not a second name.
            continue
        if phrase.casefold() in _CONTEXT:
            continue
        name = _PREFIX.sub("", phrase).strip()
        if _PREFIX.fullmatch(name + " ") or name.casefold() in _CONTEXT:
            continue
        if len(name) < 3 or name in {"Our", "In", "From", "When", "Under", "Charity", "On"}:
            continue
        names.append(name)
    if brazil:
        legal = [n for n in names if _SUFFIX.search(n)]
        if len(legal) == 1:
            return legal[0]
    return names[0] if len(names) == 1 else None


def by_number(
    question: str, register: Register, number: str, *, prefer_directory: bool = True
) -> CharityByNumber:
    direct = call("opencharities", "organizations.get", orgid=f"{register}/{number}")
    primary = register == "ew" and prefer_directory
    return CharityByNumber(
        calls=[call("uk-findthatcharity", "organizations.get", orgid="GB-CHC-" + number)]
        if primary
        else [direct],
        alternatives=[direct] if primary else [],
        number=number,
        question=question,
        scope=f"{REGISTERS[register]} charity registration",
    )


def regional_charity(text: str) -> Route | None:
    if not re.search(r"\bcharit(?:y|ies|able)\b", text, re.I):
        return None
    sc = re.search(r"\b(?:Scotland|Scottish|SC\d{6})\b", text, re.I)
    ni = re.search(r"\b(?:Northern\s+Ireland|NIC\d{6})\b", text, re.I)
    if not sc and not ni:
        return None
    if sc and ni or re.search(r"\b(?:GB-CHC|England|Wales)\b", text, re.I):
        return Route(clarify="Specify one charity register and its name or number.")
    register: Register = "sc" if sc else "ni"
    numbers = re.findall(r"\b(?:SC|NIC)?\d{5,7}\b", text, re.I)
    if len(numbers) == 1 and re.fullmatch(r"(?:SC|NIC)?\d{6}", numbers[0], re.I):
        number = numbers[0][-6:]
        return by_number(text, register, "SC" + number if sc else number)
    name = _subject(text, False)
    if numbers or not name:
        return Route(clarify=f"Give a charity name or number in {REGISTERS[register]}.")
    return DomesticRegister(
        country="GB",
        registry_region=register,
        name=name,
        question=text,
        kind="company",
        calls=[call("opencharities", "organizations.search", query=name, country=register)],
        scope=f"{REGISTERS[register]} charity registration checked by name and number",
    )


def interpret(text: str) -> Route | None:
    if regional := regional_charity(text):
        return regional
    brazil = bool(re.search(r"\b(?:CNPJ|CNAE)\b", text, re.I)) or bool(
        _BRAZIL.search(text) and _REGISTRY_TERM.search(text) and not _RELATIONSHIP.search(text)
    )
    if brazil:
        if re.search(r"(?:\d[. /-]*){14}", text):
            # A CNPJ is a typed registration number. Without this, a question that also asks
            # for a city or a start date reads its tail ("0001-70") as a postcode.
            from pergamon.intents import organizations

            return organizations.cnpj_route(text)
    elif not (
        (
            re.search(r"\b(?:England and Wales|UK|United Kingdom|British)\b", text, re.I)
            or (_UK_CHARITY_FIELD.search(text) and not _US_CUE.search(text))
        )
        and re.search(r"\bcharit(?:y|ies)\b", text, re.I)
        and not re.search(r"\d{5,7}", text)
    ):
        return None
    name = _subject(text, brazil)
    if not name:
        return None
    alternatives = []
    if brazil:
        lookup = call("gleif", "lei-records.search", query=name, field="entity.legalName", limit=10)
        if stem := _SUFFIX.sub("", name).strip():
            if stem != name:
                alternatives.append(
                    call(
                        "gleif",
                        "lei-records.search",
                        query=stem,
                        field="entity.legalName",
                        limit=10,
                    )
                )
    else:
        lookup = call("uk-findthatcharity", "organizations.search", query=name, limit=10)
        alternatives.append(call("opencharities", "organizations.search", query=name, country="ew"))
    return DomesticRegister(
        country="BR" if brazil else "GB",
        registry_region=None if brazil else "ew",
        name=name,
        question=text,
        kind="company",
        calls=[lookup],
        alternatives=alternatives,
        scope=(
            "A Brazilian registration traced through the LEI directory and checked by CNPJ"
            if brazil
            else "England and Wales charity registration checked by name and number"
        ),
    )


def _match_name(route: DomesticRegister, title: str) -> bool:
    if route.country == "GB":
        return _key(route.name) == _key(title)
    target = _key(_SUFFIX.sub("", route.name))
    candidate = _key(title)
    if _SUFFIX.search(route.name):
        if _key(route.name) == candidate:
            return True
    elif candidate in {target, target + "sa", target + "ltda"}:
        return True
    # Some registrations append a trade name. It must be in the request too.
    extra = re.fullmatch(r"(.+?)\s+(s\.?\s*a\.?)\s+(.+)", title, re.I)
    if not extra:
        return False
    name, suffix, alias = extra.groups()
    return bool(
        _key(name) == target
        and _key(route.name) in {target, _key(name + suffix)}
        and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", route.question, re.I)
    )


def _unconfirmed(run: Run, candidates: list[Pick], reason: str) -> list[Row]:
    run.note(reason, incomplete=True)
    rows = [p.row() for p in candidates]
    for row in rows:
        row.gaps["registration"] = reason
        for cell in row.fields.values():
            cell.confidence = "candidate"
    return rows


async def _charity_lookup(
    run: Run, primary: RecordCall, alternatives: list[RecordCall], size: int
) -> list[Pick]:
    records = await run.read(primary, size)
    if records or not alternatives or not run.remaining:
        return records
    error = run.report.sources[-1].error
    if not error or not error.retryable:
        return records
    run.note(
        "Find that Charity was unavailable. Checking the same England and Wales register "
        "via OpenCharities. These are two views of one register."
    )
    return await run.read(alternatives[0], size)


def _charity_row(route: CharityByNumber, pick: Pick) -> Row:
    row = pick.row()
    # A "web address" or "email address" is a published field, not the postal address.
    if re.search(r"(?<!web )(?<!email )(?<!e-mail )(?<!ip )\baddress\b", route.question, re.I):
        row.gaps["address"] = "This registration lookup excludes contact details."
    for phrase, path, present in (
        (r"company (?:registration )?number", "company_number", pick.record.identifiers),
        (r"legal (?:form|structure)", "legal_form", pick.record.facts),
        (r"when|date|registration began", "registration_date", pick.record.facts),
        (r"status|active|still registered", "status", pick.record.facts),
    ):
        if re.search(rf"\b(?:{phrase})\b", route.question, re.I) and not present.get(path):
            row.gaps[path] = "The register did not return this field."
    return row


async def _detail(run: Run, route: CharityByNumber) -> list[Pick]:
    return await _charity_lookup(run, route.calls[0], route.alternatives, 1)


async def collect(run: Run, route: DomesticRegister | CharityByNumber) -> list[Row]:
    if isinstance(route, CharityByNumber):
        details = await _detail(run, route)
        if not details:
            return []
        if details[0].record.identifiers.get("charity_number") != route.number:
            run.note("The register did not confirm the requested number.", incomplete=True)
            return []
        return [_charity_row(route, details[0])]

    field = "cnpj" if route.country == "BR" else "charity_number"
    by_id: dict[str, Pick] = {}
    variants: list[Pick] = []
    searches = route.calls if route.registry_region else route.calls + route.alternatives
    for search in searches:
        if route.registry_region:
            hits = await _charity_lookup(run, search, route.alternatives, 10)
        else:
            hits = await run.read(search, 10)
        for r in hits:
            if field in r.record.identifiers and _match_name(route, r.record.title):
                by_id[r.record.identifiers[field]] = r
            elif route.registry_region and _key(r.record.title) in {
                _key(route.name) + "ltd",
                _key(route.name) + "limited",
            }:
                variants.append(r)
        if by_id:
            break
    if not by_id and variants:
        return _unconfirmed(
            run, variants, "The legal suffix differs. Supply the exact registered name or number."
        )
    if not by_id:
        run.note("No exact registered name with a usable number. Supply the registry ID.")
        return []
    if len(by_id) != 1:
        return _unconfirmed(run, list(by_id.values()), "Several registrations require review.")
    number, candidate = next(iter(by_id.items()))
    charity = None
    if route.registry_region:
        charity = by_number(
            route.question,
            route.registry_region,
            number,
            prefer_directory=run.report.sources[candidate.source].call.provider
            == "uk-findthatcharity",
        )
        detail = await _detail(run, charity)
    else:
        detail = await run.read(call("brasilapi", "companies.get", cnpj=number), 1)
    if not detail or not (
        detail[0].record.identifiers.get(field) == number
        and _key(detail[0].record.title) == _key(candidate.record.title)
    ):
        return _unconfirmed(run, [candidate], "Name and number could not both be confirmed.")
    row = _charity_row(charity, detail[0]) if charity else detail[0].row()
    row.fields["directory_name"] = candidate.fact("title")
    row.fields["directory_number"] = candidate.fact(f"identifiers.{field}")
    row.links["registration"] = Link(
        status="match",
        reason="The directory and detail record agree on the registered name and number.",
        fields=["title", "identifiers", "directory_name", "directory_number"],
    )
    return [row]
