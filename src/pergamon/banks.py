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
from urllib.parse import urlsplit

from pydantic import JsonValue

from pergamon.intents import Route, call
from pergamon.questions import Fact, Link, Row
from pergamon.research import RecordCall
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
# A leading article is never part of a registered name.
_ARTICLES = frozenset({"the", "a", "an"})
# "FDIC-insured Foo Bank" describes the bank's status; "FDIC-insured" is not part of its name.
_STATUS_DESCRIPTOR = re.compile(r"^\s*(?:fdic|federally)[\s-]+insured\b[\s,-]*", re.I)
# A domain label drops the spaces of the name it stands for, so compare compacted forms.
_COMPACT_SUFFIX = frozenset(
    (
        "bank",
        "banks",
        "bankna",
        "na",
        "bancorp",
        "bancorporation",
        "bancshares",
        "trust",
        "company",
        "co",
        "corporation",
        "corp",
        "inc",
        "incorporated",
        "financial",
        "holding",
        "holdings",
        "group",
        "fsb",
        "ssb",
        "savings",
        "national",
    )
)
Confidence = Literal["direct", "candidate"]


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _named(text: str) -> list[str]:
    """Tokens of a name, without a leading status descriptor or article.

    An ampersand reads as "and": publishers spell the same name both ways.
    """
    tokens = normalized(_STATUS_DESCRIPTOR.sub("", text).replace("&", " and ")).split()
    while tokens and tokens[0] in _ARTICLES:
        tokens.pop(0)
    return tokens


def _compact(text: str) -> str:
    return "".join(re.findall(r"[a-z0-9]", text.casefold()))


def core_name(text: str) -> str:
    """The name without a status descriptor or leading article, keeping its letter case."""
    bare = _STATUS_DESCRIPTOR.sub("", text.strip()).strip()
    return re.sub(r"^\s*(?:the|a|an)\s+", "", bare, flags=re.I).strip(" ,") or text.strip(" ,")


def possessive_state(text: str) -> tuple[str | None, str]:
    """Separate a possessive state qualifier from the institution name."""
    match = re.match(r"\s*([A-Za-z]+(?:[ .][A-Za-z]+)*)['\u2019]s\s+", text)
    if match is None:
        return None, text
    code = _state_code(match[1])
    if code is None:
        return None, text
    rest = text[match.end() :].strip(" ,")
    return (code, rest) if rest else (None, text)


def _state_code(value: str) -> str | None:
    key = value.strip(" ,.;:?").casefold()
    if key in {"d.c.", "dc"}:
        return "DC"
    if key in US_STATES:
        return US_STATES[key]
    upper = key.upper()
    return upper if upper in STATE_CODES else None


_STATE_NAME_BY_CODE = {code: name for name, code in US_STATES.items()}


def _place_qualifier(tail: list[str], city: str | None, state: str | None) -> bool:
    """True when the tail is corporate words plus "of <city>[, <state>]" of the record's office."""
    place = normalized(city or "").split()
    if not place:
        return False
    allowed = [place]
    if state:
        allowed.append([*place, state.casefold()])
        if state in _STATE_NAME_BY_CODE:
            allowed.append([*place, *normalized(_STATE_NAME_BY_CODE[state]).split()])
    return any(
        tail[at] == "of"
        and all(word in _SUFFIX for word in tail[:at])
        and tail[at + 1 :] in allowed
        for at in range(len(tail))
    )


def matches_name(
    title: str, subject: str, *, city: str | None = None, state: str | None = None
) -> bool:
    """True only when the publisher title is the subject or adds a corporate suffix.

    A publisher can also append "of <City>, <State>" naming its own head office; that
    qualifier counts only when it is the place the same record publishes.
    """
    title_tokens, subject_tokens = _named(title), _named(subject)
    if not subject_tokens:
        return False
    if title_tokens == subject_tokens:
        return True
    tail = title_tokens[len(subject_tokens) :]
    if title_tokens[: len(subject_tokens)] != subject_tokens or not tail:
        return False
    return all(word in _SUFFIX for word in tail) or _place_qualifier(tail, city, state)


def matches_label(title: str, label: str) -> bool:
    """True when a website label names the publisher title once spaces are dropped."""
    compact_title, compact_label = _compact(title), _compact(label)
    if len(compact_label) < 3:
        return False
    if compact_title == compact_label:
        return True
    if not compact_title.startswith(compact_label):
        return False
    return compact_title[len(compact_label) :] in _COMPACT_SUFFIX


_LABEL_MORPHEMES = (
    "bancorporation",
    "bancshares",
    "bancorp",
    "bankna",
    "banking",
    "savings",
    "trust",
    "bank",
    "fsb",
    "ssb",
)


def label_name(label: str) -> str:
    """Restore the space a hostname label drops before a corporate morpheme."""
    lowered = label.casefold()
    for morpheme in _LABEL_MORPHEMES:
        if lowered.endswith(morpheme) and len(label) > len(morpheme):
            head = label[: len(label) - len(morpheme)]
            return f"{head} {label[len(head) :]}" if head else label
    return label


def starts_name(title: str, stem: str) -> bool:
    """True when the publisher title begins with the whole words of a name stem."""
    title_tokens, stem_tokens = _named(title), _named(stem)
    return bool(stem_tokens) and title_tokens[: len(stem_tokens)] == stem_tokens


def split_place_suffix(question: str, name: str) -> tuple[str, str | None, str | None]:
    """Separate a trailing "of <City>" the question follows with ", <State>" from a name.

    The city is evidence about the head office, not part of the registered name, unless
    nothing distinctive is left without it ("Bank of Utica") or it is itself a state.
    """
    at = question.find(name)
    head, sep, place = name.rpartition(" of ")
    if at < 0 or not sep or normalized(place) in US_STATES:
        return name, None, None
    rest = question[at + len(name) :].lstrip()
    state, _ = _state_from(rest.removeprefix(",")) if rest.startswith(",") else (None, "")
    if state is None or not set(_named(head)) - _SUFFIX:
        return name, None, None
    return head, place, state


def _headquarters(facts: Mapping[str, JsonValue]) -> tuple[str | None, str | None]:
    value = facts.get("headquarters")
    if not isinstance(value, str):
        return None, None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    city = parts[0] if parts else None
    state = _state_code(parts[-1]) if len(parts) > 1 else None
    return city, state


def _state_from(text: str) -> tuple[str | None, str]:
    """Split a state off the start of text, ignoring any prose that follows it."""
    words = text.strip().strip(" ,").split()
    for take in range(min(3, len(words)), 0, -1):
        code = _state_code(" ".join(words[:take]))
        if code is not None:
            return code, " ".join(words[take:])
    if words:
        head = re.match(r"([A-Z]{2})(?![A-Za-z])", words[0])
        if head and head[1] in STATE_CODES:
            return head[1], " ".join(words[1:])
    return None, " ".join(words)


def _leading_place(text: str) -> tuple[str | None, str | None]:
    """Parse the place at the start of text: 'Attica, Ohio', 'Pine Bluff', 'Tempe, AZ'."""
    raw = re.split(r"[.;?!]", text, maxsplit=1)[0].strip(" ,")
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts or not parts[0][:1].isupper():
        return None, None
    if len(parts) == 1 and raw.casefold() in US_STATES:
        return None, US_STATES[raw.casefold()]
    city = parts[0]
    state: str | None = None
    if len(parts) > 1:
        state, _ = _state_from(parts[1])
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
    r"(?:\bbranch(?:es)?(?:\s+office(?:s)?)?|(?<!head )(?<!main )(?<!home )(?<!principal )"
    r"\boffices?|\blocations?)\b[^.;?!]{0,60}?\b(?:in|at|near)\s+",
    re.I,
)
# A location in a clause about the person asking describes that person, not the bank.
_ACTOR = re.compile(
    r"\b(?:depositors?|account holders?|owners?|business owners?|residents?|customers?|"
    r"savers?|investors?|readers?|users?|taxpayers?|farmers?|households?|individuals?|"
    r"borrowers?|entrepreneurs?|small businesses?)\b",
    re.I,
)
_BANKISH = re.compile(
    r"\b(?:banks?|lender|institution|company|corporation|holding|holdings|trust|savings|"
    r"financial|bancorp\w*|bancshares)\b",
    re.I,
)
_LOCATED = re.compile(r"\b(?:in|at|near)\s+")
# A branch location may precede the word "branch" and the bank name.
# A place name can join capitalised words with a lowercase connector ("Truth or Consequences").
_PLACE_WORD = r"(?:(?:or|of|the|de|del|la|le|du|and|on|upon|by)\s+){0,2}[A-Z][\w.'\u2019-]*"
_PLACE_BEFORE = re.compile(
    rf"\b((?:[A-Z][\w.'\u2019-]*)(?:\s+{_PLACE_WORD}){{0,2}}"
    rf"(?:,\s*[A-Z][\w.'\u2019-]*(?:\s+{_PLACE_WORD}){{0,2}})?)\s+(?:branch|office)\b"
)
_STREET = re.compile(
    r"\b(?:on|at)\s+((?:\d{1,6}\s+)?[A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,4}\s+"
    r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Drive|Dr\.?|Lane|Ln\.?|"
    r"Way|Parkway|Pkwy\.?|Place|Pl\.?|Court|Ct\.?)\b)"
)


def _sentence_start(text: str, index: int) -> int:
    return max([0, *(m.end() for m in re.finditer(r"[.;?!]\s", text[:index]))])


def _actor_owns_place(question: str, index: int) -> bool:
    """True when the nearest preceding clause subject is the person, not the bank."""
    clause = question[_sentence_start(question, index) : index]
    heads = [
        *((m.end(), 0) for m in _ACTOR.finditer(clause)),
        *((m.end(), 1) for m in _BANKISH.finditer(clause)),
    ]
    return bool(heads) and max(heads)[1] == 0


def _state_topic(question: str, name: str) -> bool:
    """Recognize a clause about the banks in a state."""
    pattern = re.compile(rf"(?:^|[.;:!?]\s)\s*{re.escape(name)}\b", re.I)
    for match in pattern.finditer(question):
        start = match.end() - len(name)
        sentence = re.split(r"[.;?!]", question[match.end() :], maxsplit=1)[0]
        if _BANKISH.search(sentence) and not _actor_owns_place(question, start):
            return True
    return False


def _states_named(question: str) -> frozenset[str]:
    """Every state the question names, whatever role it gives it."""
    return frozenset(
        US_STATES[name]
        for name in _STATE_NAMES
        if re.search(rf"\b{re.escape(name)}\b", question, re.I)
    )


def branch_street(question: str) -> str | None:
    """The street a branch question attaches to one of the institution's offices."""
    match = _STREET.search(question)
    return match[1].strip() if match else None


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
    own_state, stem = possessive_state(subject or "")
    head_city, head_state = _anchored_place(question, _HQ_ANCHOR)
    branch_city, branch_state = _anchored_place(question, _BRANCH_ANCHOR)
    branch_zone = len(question)
    if branch := _BRANCH_ANCHOR.search(question):
        branch_zone = branch.start()
    elif lead := _PLACE_BEFORE.search(question):
        words = set(normalized(lead[1]).split())
        if not words & set(normalized(subject or "").split()) and not _BANKISH.search(lead[1]):
            branch_city, branch_state = _leading_place(lead[1])
            branch_zone = lead.start()
    if head_city is None:
        for match in _LOCATED.finditer(question):
            if match.start() >= branch_zone or _actor_owns_place(question, match.start()):
                continue
            city, state = _leading_place(question[match.end() :][:80])
            if city and state:
                head_city, head_state = city, state
                break
    if head_state is None:
        head_state = own_state
    inside = " " + normalized(stem) + " "
    if head_state is None:
        named_states = _states_named(question)
        for name in _STATE_NAMES:
            if " " + name + " " in inside:
                continue
            qualifier = re.search(rf"\b{re.escape(name)}\s+banks?\b", question, re.I)
            if qualifier and not _actor_owns_place(question, qualifier.start()):
                head_state = US_STATES[name]
                break
            if named_states == {US_STATES[name]} and _state_topic(question, name):
                head_state = US_STATES[name]
                break
            located = re.search(rf"\bin\s+{re.escape(name)}\b", question, re.I)
            if (
                located
                and located.start() < branch_zone
                and not _actor_owns_place(question, located.start())
            ):
                head_state = US_STATES[name]
                break
    if head_state is None:
        for match in re.finditer(r"\bin\s+([A-Z]{2})\b", question):
            if match[1] in STATE_CODES and not _actor_owns_place(question, match.start()):
                head_state = match[1]
                break
        else:
            for match in re.finditer(r"\b([A-Z]{2})\s+banks?\b", question):
                if match[1] in STATE_CODES and not _actor_owns_place(question, match.start()):
                    head_state = match[1]
                    break
    return head_city, head_state, branch_city, branch_state


def office_geography(
    question: str, subject: str | None
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    """Like bank_geography for a question about one of the bank's offices.

    A place the question attaches to the office, even before the word "branch" as in
    "Where in Haines, Alaska does it operate one?", is the office place.  It is never
    used to filter the head office unless the question says the bank is based there.
    The fifth value is the state kept only to break a tie between same-named banks.
    """
    head_city, head_state, branch_city, branch_state = bank_geography(question, subject)
    if (
        head_city
        and branch_city is None
        and branch_state is None
        and _HQ_ANCHOR.search(question) is None
    ):
        return None, None, head_city, head_state, head_state
    hint = branch_state if head_state is None else None
    return head_city, head_state, branch_city, branch_state, hint


class BankQuery(Route):
    """One named bank, with the geography and report the question attached to it."""

    wants: Literal["institution", "financials", "branches"] = "institution"
    head_city: str | None = None
    head_state: str | None = None
    branch_city: str | None = None
    branch_state: str | None = None
    branch_street: str | None = None
    # The question asks for the institution's main office, not a place-named branch.
    main_office: bool = False
    # A state used only to choose between same-named institutions.
    state_hint: str | None = None
    # A trailing city can be part of a registered name.
    name_place: str | None = None
    # A website label the question supplied, used only as a registry search key.
    domain: str | None = None
    host: str | None = None
    wants_charter: bool = False
    report_date: date | None = None
    metric: str | None = None
    rssd: bool = False


def _other_spelling(call_: RecordCall) -> RecordCall | None:
    """The same search with "&" and "and" swapped, for a name the publisher spells the other way."""
    name = call_.options.get("name")
    if not isinstance(name, str):
        return None
    if "&" in name:
        swapped = re.sub(r"\s*&\s*", " and ", name)
    elif re.search(r"\band\b", name, re.I):
        swapped = re.sub(r"\s+and\s+", " & ", name, flags=re.I)
    else:
        return None
    return call_.model_copy(update={"options": {**call_.options, "name": swapped}})


def _cert(pick: Pick) -> int | None:
    value = pick.record.identifiers.get("fdic_cert")
    return int(value) if value and value.isdigit() else None


def _located(picks: list[Pick], route: BankQuery) -> list[Pick]:
    """Keep institutions published at the head-office place the question attached."""
    kept: list[Pick] = []
    for pick in picks:
        city, state = _headquarters(pick.record.facts)
        if route.head_city and normalized(city or "") != normalized(route.head_city):
            continue
        if route.head_state and state != route.head_state:
            continue
        kept.append(pick)
    return kept


def _has_website(pick: Pick, requested: str) -> bool:
    address = pick.record.facts.get("website")
    if not isinstance(address, str):
        return False
    try:
        host = urlsplit(address).hostname
    except ValueError:
        return False
    return bool(host and host.removeprefix("www.") == requested)


def _named_at_office(pick: Pick, wanted: str) -> bool:
    city, state = _headquarters(pick.record.facts)
    return matches_name(pick.record.title, wanted, city=city, state=state)


def _select_institution(picks: list[Pick], route: BankQuery) -> tuple[list[Pick], str | None]:
    subject = route.subject or ""
    if route.host:
        matching = [pick for pick in picks if _has_website(pick, route.host)]
        if not matching:
            return [], "The registry did not confirm a matching website for this bank."
        picks = matching
    if route.head_city or route.head_state:
        picks = _located(picks, route)
        if not picks:
            return [], "No institution had the requested head-office location."
    names = [subject, f"{subject} of {route.name_place}"] if route.name_place else [subject]
    named = [
        pick for pick in picks if any(_named_at_office(pick, wanted) for wanted in names)
    ] if subject else []
    if not named and route.domain:
        named = [pick for pick in picks if matches_label(pick.record.title, route.domain)]
    if not named:
        # A question can name only part of a registered name, such as one word of a
        # hyphenated title.  That is the subject only when the head office agrees.
        stem = [
            pick for pick in picks if starts_name(pick.record.title, subject or route.domain or "")
        ]
        if len(stem) == 1 and (route.head_city or route.head_state or route.host):
            return stem, None
        if stem:
            return stem, "Only part of the institution name matched. Specify its head office."
        return [], "No returned institution name matched the requested bank."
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
    if pick.record.facts.get("location"):
        fields["location"] = _fact(pick, "facts.location", confidence)
    if pick.record.facts.get("jurisdiction"):
        fields["headquarters_state"] = _fact(pick, "facts.jurisdiction", confidence)
    if pick.record.facts.get("website"):
        fields["website"] = _fact(pick, "facts.website", confidence)
    charter_gaps: dict[str, str] = {}
    if route.wants_charter:
        # The registry publishes a charter class and the institution's own state.
        # Neither is stated as a chartering state unless the record carries one.
        code = pick.record.facts.get("BKCLASS")
        code = code.strip() if isinstance(code, str) else None
        if code:
            fields["charter_class_code"] = _fact(pick, "facts.BKCLASS", confidence)
        if pick.record.facts.get("CHRTAGNT"):
            fields["chartering_authority"] = _fact(pick, "facts.CHRTAGNT", confidence)
        charter = next(
            (
                key
                for key in ("chartering_state", "charter_state")
                if isinstance(pick.record.facts.get(key), str)
            ),
            None,
        )
        if charter:
            fields["chartering_state"] = _fact(pick, f"facts.{charter}", confidence)
        elif code is not None and code.upper() == "N":
            charter_gaps["chartering_state"] = (
                "The bank has a national charter. Its headquarters state is a separate fact."
            )
        elif isinstance(pick.record.facts.get("jurisdiction"), str):
            fields["chartering_state"] = _fact(pick, "facts.jurisdiction", "candidate")
            charter_gaps["chartering_state"] = "The registry identifies an office state only."
        else:
            charter_gaps["chartering_state"] = "No chartering state was published."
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
    for name, reason in charter_gaps.items():
        row.gaps[name] = reason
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


_STREET_TYPE = {
    "st": "street",
    "street": "street",
    "ave": "avenue",
    "av": "avenue",
    "avenue": "avenue",
    "rd": "road",
    "road": "road",
    "blvd": "boulevard",
    "boulevard": "boulevard",
    "dr": "drive",
    "drive": "drive",
    "ln": "lane",
    "lane": "lane",
    "pkwy": "parkway",
    "parkway": "parkway",
    "pl": "place",
    "place": "place",
    "ct": "court",
    "court": "court",
    "hwy": "highway",
    "highway": "highway",
}


def _street_words(text: str) -> list[str]:
    return [_STREET_TYPE.get(word, word) for word in normalized(text).split()]


def _street_matches(address: str, street: str) -> bool:
    """True when the published address contains the street the question named."""
    house = re.findall(r"\b\d{1,6}\b", normalized(street))
    published = _street_words(address)
    if house and house[0] not in published:
        return False
    wanted = [word for word in _street_words(street) if not word.isdigit()]
    if not wanted:
        return True
    return any(
        published[start : start + len(wanted)] == wanted
        for start in range(len(published) - len(wanted) + 1)
    )


def _branch_matches(pick: Pick, route: BankQuery) -> bool:
    address = pick.record.facts.get("address")
    if not isinstance(address, str):
        return False
    if route.main_office and pick.record.facts.get("place_type") != "bank main office":
        return False
    city, state = _address_parts(address)
    if route.branch_city and normalized(city or "") != normalized(route.branch_city):
        return False
    if route.branch_state and state != route.branch_state:
        return False
    if route.branch_street and not _street_matches(address, route.branch_street):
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


async def _verify_charter(run: Run, institution: Pick, row: Row) -> None:
    """Use the office state to choose a roster. Only the issuing register can confirm it."""
    facts = institution.record.facts
    city, state = _headquarters(facts)
    if not city or state not in {"WA", "ND"} or facts.get("CHRTAGNT") != "STATE":
        return
    matches = await run.read(
        call(
            "us-bank-charters",
            "institutions.search",
            state=state,
            name=institution.record.title,
            limit=2,
        ),
        2,
    )
    if len(matches) != 1:
        run.note("No unique charter roster record matched this name.", incomplete=True)
        return
    roster = matches[0]
    registered = roster.record.facts
    website = registered.get("website")
    if not isinstance(website, str):
        run.note("The charter roster has no website to verify the bank.", incomplete=True)
        return
    roster_host = urlsplit(website).hostname
    if not (
        normalized(roster.record.title) == normalized(institution.record.title)
        and _headquarters(registered) == (city, state)
        and registered.get("jurisdiction") == facts.get("jurisdiction")
        and roster_host
        and _has_website(institution, roster_host.removeprefix("www."))
    ):
        run.note("The state roster and federal record do not agree on the bank.", incomplete=True)
        return
    row.fields["chartering_state"] = roster.fact("facts.jurisdiction")
    row.fields["register_name"] = roster.fact("title")
    row.fields["register_website"] = roster.fact("facts.website")
    row.fields["register_headquarters"] = roster.fact("facts.headquarters")
    row.links["charter"] = Link(
        status="match",
        reason="The regulator and FDIC agree on bank name, headquarters and website.",
        fields=[
            "name",
            "headquarters",
            "website",
            "register_name",
            "register_headquarters",
            "register_website",
        ],
    )
    row.gaps.pop("chartering_state", None)


async def collect(run: Run, route: Route) -> list[Row]:
    """Resolve one named bank and return rows cited from the publisher's records."""
    if not isinstance(route, BankQuery):
        raise TypeError("collect() needs a BankQuery")
    if not route.calls:
        return []
    columns = ("BKCLASS", "CHRTAGNT") if route.wants_charter else ()
    direct = route.calls[0].capability.endswith(".get")
    if direct:
        picks = await run.read(route.calls[0], 1, columns=columns)
        if not picks:
            run.note("The publisher returned no institution for the requested identifier.")
            return []
        chosen = institution = picks[0]
    else:
        picks = await run.read(route.calls[0], 20)
        named, problem = _select_institution(picks, route) if picks else ([], None)
        if not named and (other := _other_spelling(route.calls[0])) is not None:
            # The registry spells "&" and "and" differently from bank to bank, and a search
            # for one spelling never returns the other.
            other_picks = await run.read(other, 20)
            other_named, other_problem = (
                _select_institution(other_picks, route) if other_picks else ([], None)
            )
            if other_named:
                picks, named, problem = other_picks, other_named, other_problem
        if not picks:
            run.note(f"No active FDIC institution matched {route.subject or 'the requested name'}.")
            return []
        if problem and not named:
            run.note(problem)
            return []
        tied = [
            pick for pick in named if _headquarters(pick.record.facts)[1] == route.state_hint
        ]
        if problem and len(named) > 1 and route.state_hint and len(tied) == 1:
            # Same-named institutions: the office place is evidence only for the one
            # headquartered there, so the answer is cited but marked as an inference.
            named, problem = tied, None
            run.note(
                f"Several institutions share this name; the one headquartered in "
                f"{route.state_hint} was used.",
                incomplete=True,
            )
        if problem:
            run.note(problem, incomplete=True)
            return [_institution_row(pick, route, confidence="candidate") for pick in named]
        chosen = named[0]
    cert = _cert(chosen)
    if cert is None:
        run.note("The selected institution did not publish a certificate number.", incomplete=True)
        return []
    if not direct:
        detail = await run.read(
            call("fdic-banks", "institutions.get", cert=cert), 1, columns=columns
        )
        institution = detail[0] if detail else chosen
        if not detail:
            run.note("The institution detail record was unavailable; the search row is cited.")
    expected = route.calls[0].options.get("cert") if direct else cert
    if _cert(institution) != expected or (route.host and not _has_website(institution, route.host)):
        run.note("The detail record conflicts with the requested bank identity.", incomplete=True)
        return []
    identity = _institution_row(institution, route)
    if route.wants_charter and "chartering_state" in identity.fields:
        await _verify_charter(run, institution, identity)
        fact = identity.fields["chartering_state"]
        if fact.confidence == "candidate":
            run.note(
                "The state shown is the institution's own state; the record does not "
                "separately publish a chartering state."
            )

    if route.wants == "branches":
        # Read the office list in explicit pages: a requested office can sit past the
        # first page, and only the office that matches the requested place is cited.
        branches: list[Pick] = []
        offset = 0
        listed: int | None = None
        while True:
            page = await run.read(
                call("fdic-banks", "locations.search", cert=cert, limit=20, offset=offset), 20
            )
            if not page:
                break
            branches.extend(page)
            if any(_branch_matches(pick, route) for pick in branches):
                break
            last = run.report.sources[-1] if run.report.sources else None
            listed = getattr(getattr(last, "page", None), "total", None)
            offset += len(page)
            if not listed or offset >= listed:
                break
        selected = [pick for pick in branches if _branch_matches(pick, route)]
        if not selected:
            where = ", ".join(
                part
                for part in (route.branch_street, route.branch_city, route.branch_state)
                if part
            )
            run.note(
                f"No match among the offices checked for {institution.record.title}"
                + (f" at {where}" if where else "")
                + ".",
                incomplete=True,
            )
            if listed and len(branches) < listed:
                run.note(
                    f"Only {len(branches)} of {listed} listed offices were read.", incomplete=True
                )
            gap = "No listed office matched the requested branch location."
            return [_institution_row(institution, route, gap=gap)]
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
