"""Discover a domestic registration by name and confirm it on the issuing register."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from pergamon.intents import Route, call
from pergamon.questions import Link, Row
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
_SUFFIX = re.compile(r"\s+(?:S\.?A\.?|LTDA\.?|Limitada)$", re.I)
_CONTEXT = {
    "charity commission",
    "commission for england and wales",
    "england and wales",
    "the register",
    "brazil",
    "brazilian",
    "england",
    "wales",
    "register",
    "united kingdom",
}


class DomesticRegister(Route):
    country: Literal["BR", "GB"]
    name: str
    question: str


def _key(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value)
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return "".join(re.findall(r"\w+", plain.casefold().removeprefix("the ")))


def _subject(text: str, brazil: bool) -> str | None:
    names: list[str] = []
    text = re.sub(r"\.\s+(?=[A-Z][a-z])", ".|", text)
    text = re.sub(r"\b(?:UK|CNPJ|CNAE)\b", " ", text)
    for match in _SPAN.finditer(text):
        phrase = re.sub(r"['’]s$", "", match[0])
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


def interpret(text: str) -> DomesticRegister | None:
    brazil = bool(re.search(r"\b(?:CNPJ|CNAE)\b", text, re.I))
    if brazil:
        if re.search(r"(?:\d[. /-]*){14}", text):
            return None
    elif not (
        re.search(r"\b(?:England and Wales|UK|United Kingdom|British)\b", text, re.I)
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
    return DomesticRegister(
        country="BR" if brazil else "GB",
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


async def collect(run: Run, route: DomesticRegister) -> list[Row]:
    brazil = route.country == "BR"
    field = "cnpj" if brazil else "charity_number"
    by_id: dict[str, Pick] = {}
    for search in route.calls + route.alternatives:
        for r in await run.read(search, 10):
            if field in r.record.identifiers and _match_name(route, r.record.title):
                by_id[r.record.identifiers[field]] = r
        if by_id:
            break
    if not by_id:
        run.note("No exact registered name with a usable number. Supply the registry ID.")
        return []
    if len(by_id) != 1:
        return _unconfirmed(run, list(by_id.values()), "Several registrations require review.")
    number, candidate = next(iter(by_id.items()))
    lookup = (
        call("brasilapi", "companies.get", cnpj=number)
        if brazil
        else call("uk-findthatcharity", "organizations.get", orgid="GB-CHC-" + number)
    )
    detail = await run.read(lookup, 1)
    if not detail or not (
        detail[0].record.identifiers.get(field) == number
        and _key(detail[0].record.title) == _key(candidate.record.title)
    ):
        return _unconfirmed(run, [candidate], "Name and number could not both be confirmed.")
    row = detail[0].row()
    row.fields["directory_name"] = candidate.fact("title")
    row.fields["directory_number"] = candidate.fact(f"identifiers.{field}")
    row.links["registration"] = Link(
        status="match",
        reason="The directory and detail record agree on the registered name and number.",
        fields=["title", "identifiers", "directory_name", "directory_number"],
    )
    return [row]
