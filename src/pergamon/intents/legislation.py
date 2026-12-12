"""Route English questions about parliamentary members, votes and bills.

The registered sources publish member rosters, bill lists and division lists for
the Houses of the Oireachtas, the UK Parliament, the European Parliament, the
House of Commons of Canada and the Scottish Parliament.  Their capabilities
expose narrow filters, so a call is emitted only when the requested filter
exists in the adapter's option model.  A filter the source does not publish (an
MEP's member state, a Dáil constituency, a Canadian bill number) is reported as
unsupported rather than silently dropped: a broadened page answers a different
question.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

from pergamon.intents import Route, call

SMALL = 10
PAGE = 50


class ChamberFilter(Route):
    """Records of one chamber, selected after retrieval.

    The Oireachtas adapters accept ``limit``/``skip`` only: neither the member
    roster nor the division feed can be filtered by chamber at the source.  Wiring
    the parent still owes: add ``houses`` (members) and ``house`` (divisions) to
    ``_SOURCE_FACTS`` for ``ireland-oireachtas`` in ``research.py`` so the value
    survives compaction, then drop picks whose ``facts[record_field]`` does not
    contain ``chamber`` before selection, and note the page as filtered after
    retrieval rather than an exhaustive chamber listing.
    """

    chamber: Literal["Dáil", "Seanad"]
    record_field: str


_MEMBERS = re.compile(
    r"\b(?:members?|mps?|meps?|tds?|msps?|senators?|peers?|deputies|represents?|roster)\b", re.I
)
_VOTES = re.compile(r"\b(?:votes?|voted|voting|divisions?|ballots?)\b", re.I)
_BILLS = re.compile(r"\b(?:bills?|legislation|legislative|statutes?|enacted|acts?|laws?)\b", re.I)
_ANCHOR = re.compile(
    r"\b(?:parliaments?|parliamentary|legislatures?|legislators?|chambers?|backbench\w*|"
    r"westminster|holyrood|d[áa]il|seanad|oireachtas|house of commons|house of lords)\b",
    re.I,
)
_SENATE = re.compile(r"\b(?:senate|senators?)\b", re.I)
_IRELAND = re.compile(r"\b(?:ireland|irish|d[áa]il|seanad|oireachtas|tds?|teachta[ií])\b", re.I)
_CANADA = re.compile(r"\b(?:canada|canadian|ottawa|openparliament)\b", re.I)
_SCOTLAND = re.compile(r"\b(?:scotland|scottish|holyrood|msps?)\b", re.I)
_EU = re.compile(r"\b(?:eu|e\.u\.|european union|european parliament|brussels|meps?)\b", re.I)
_UK = re.compile(
    r"\b(?:uk|u\.k\.|united kingdom|great britain|britain|british|westminster|"
    r"house of commons|house of lords|commons|lords|mps?|peers?|england|english|"
    r"wales|welsh|northern ireland)\b",
    re.I,
)
_US = re.compile(
    r"\b(?:usa|u\.s\.a?\.?|united states|american|congress|congressional|congressman|"
    r"congresswoman|capitol hill)\b",
    re.I,
)
_US_ABBREV = re.compile(r"\bUS\b")

# A question in these domains belongs to another route, not to this one.
_OTHER_DOMAIN = re.compile(
    r"\b(?:jobs?|hiring|vacanc\w+|salar(?:y|ies)|expenses|compan(?:y|ies)|corporation|ceo|"
    r"startup|revenue|profit|stock price|share price|earnings|awards?|grants?|procurement|"
    r"tender|contract award|city council|town council|school board|mayor|zoning|permits?|"
    r"licen[cs]es?|restaurants?|weather|flight)\b",
    re.I,
)
_PRIVATE = re.compile(
    r"\b(?:home address|private (?:email|phone|number|address)|personal (?:email|phone|"
    r"mobile|address)|individual vote|personal vote)\b",
    re.I,
)
# Division totals are published; a named person's own vote is not.
_COLLECTIVE_VOTE = re.compile(
    r"\bhow did (?:the )?(?:d[áa]il|seanad|oireachtas|parliament|house|commons|lords|senate|"
    r"meps?|mps?|tds?|msps?|members?|senators?|congress|deputies|peers?)\s+"
    r"(?:vote|divide|split)\b",
    re.I,
)
_NAMED_VOTE = re.compile(
    r"\b[Hh]ow did (?:the )?[A-Z][\w'’\-]+(?:\s+[A-Z][\w'’\-]+)+[^.?]{0,25}?\bvote"
)
# No adapter takes a subject, so a vote described by its subject cannot be filtered.
_SUBJECT = re.compile(
    r"\b(?:on|about|regarding|concerning|for|against)\s+(?:the\s+)?[a-z]\w+", re.I
)
_GEOGRAPHIC = re.compile(
    r"\b(?:from|for|representing|elected in|sitting in)\s+(?:the\s+)?"
    r"(?:[A-Z][\w'’\-]+(?:\s+[A-Z][\w'’\-]+){0,3}|[A-Z]{2,3})\b"
)
_SEAT = re.compile(
    r"\b(?:constituenc(?:y|ies)|electoral (?:area|district)|riding|ward|seat)\b", re.I
)
_BILL_TITLE = re.compile(r"\bbill\s+(?:no\.?\s*|number\s*|#\s*)?[A-Z0-9]|\b[a-z]-?\d{1,4}\b")
_RELATIVE_DATE = re.compile(
    r"\b(?:yesterday|today|tonight|last (?:week|month|night|session)|this (?:week|month)|"
    r"past (?:week|month))\b",
    re.I,
)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_ISO = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
_NAMED_DATE = re.compile(
    r"\b(\d{1,2})\s+(january|february|march|april|may|june|july|august|september|"
    r"october|november|december)\s+(20\d{2})\b",
    re.I,
)
_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_TERM = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:european\s+)?parliamentary\s+term\b"
    r"|\bparliamentary\s+term\s+(\d{1,2})\b"
    r"|\b(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:parliamentary\s+)?term\b"
    r"|\b(?:the\s+)?(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+"
    r"(?:european\s+)?(?:parliamentary\s+)?term\b",
    re.I,
)
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
}
_MEMBER_ID = re.compile(
    r"\b(?:(?:parliament|commons|lords|westminster)\s+)?(?:member|mp)\s*"
    r"(?:id|no\.?|number)?\s*#?\s*(\d{1,7})\b",
    re.I,
)
_EU_COUNTRIES = frozenset(
    """austria belgian belgium bulgaria bulgarian croatia croatian cyprus czech czechia
    denmark danish dutch estonia estonian finland finnish france french german germany
    greece greek hungary hungarian ireland irish italian italy latvia latvian lithuania
    lithuanian luxembourg malta maltese netherlands poland polish portugal portuguese
    romania romanian slovak slovakia slovenia slovenian spain spanish sweden swedish
    """.split()
)
# Legislatures with no registered source; naming one is not a question to guess at.
_UNCOVERED = re.compile(
    r"\b(?:bundestag|knesset|riksdag|storting|folketing|eduskunta|lok sabha|rajya sabha|"
    r"sejm|verkhovna rada|cortes|senado|assembleia|assemblee|national assembly|diet|"
    r"australia|australian|new zealand|germany|german|france|french|spain|spanish|italy|"
    r"italian|india|indian|japan|japanese|china|chinese|russia|russian|south africa|"
    r"nigeria|kenya|ghana|israel|israeli|turkey|turkish|mexico|mexican|argentina|brazil|"
    r"brazilian|portugal|portuguese|netherlands|belgium|belgian|sweden|swedish|norway|"
    r"norwegian|denmark|danish|finland|finnish|poland|polish|greece|greek|czech|austria|"
    r"switzerland|swiss)\b",
    re.I,
)

_LEAD_WORDS = frozenset(
    """who what which how when where tell give find list show is are was were did does do me
    about for of in on from recent latest new any the a an please can could would i we current
    serving""".split()
)
_ROLE_WORDS = frozenset(
    """mp mps msp msps td tds mep meps parliament parliamentary house commons lords oireachtas
    dáil seanad westminster holyrood european union canada canadian scotland scottish ireland
    irish britain british kingdom united brussels ottawa member members senator senators peer
    peers division divisions bill bills legislation vote votes senate current serving former and
    the us uk eu""".split()
)
_QUOTED = re.compile(r"[\"“”']([A-Z][\w'’\- ]{3,60})[\"“”']")
_NAMED = re.compile(r"\b(?:named|called|known as)\s+([A-Z][\w'’\- ]{2,60})")
_ROLE_NAME = re.compile(
    r"\b(?:mps?|msps?|tds?|meps?|members?|senators?|peers?)\s+"
    r"([A-Z][\w'’\-]+(?:\s+[A-Z][\w'’\-]+){0,3})\b"
)
_CAP_RUN = re.compile(r"\b([A-ZÀ-Þ][\w'’\-]*(?:\s+(?:[A-ZÀ-Þ][\w'’\-]*|[A-ZÀ-Þ]\.)){1,5})\b")

_WHICH = (
    "Which parliament: the Houses of the Oireachtas (Ireland), the UK Parliament, the "
    "European Parliament, the House of Commons of Canada or the Scottish Parliament?"
)
_NO_US = (
    "No United States congressional source is registered. The parliamentary sources cover "
    "Ireland, the United Kingdom, the European Parliament, Canada and Scotland."
)
_NO_COVERAGE = (
    "No registered source covers that legislature. Parliamentary sources here cover Ireland, "
    "the United Kingdom, the European Parliament, Canada and Scotland."
)
_NO_PRIVATE = (
    "Private contact details and individual voting records are not published in these "
    "parliamentary sources; only rosters, bill lists and division tallies are available."
)
_NO_NAME_FILTER = (
    "This source lists records by page only: it cannot be filtered by name, seat or party, so "
    "a broadened page would answer a different question."
)


def _refuse(message: str) -> Route:
    return Route(unsupported=message)


def _chamber_page(capability: str, chamber: Literal["Dáil", "Seanad"], field: str) -> ChamberFilter:
    kind = "divisions" if capability == "divisions.list" else "member records"
    return ChamberFilter(
        calls=[call("ireland-oireachtas", capability, limit=PAGE)],
        chamber=chamber,
        record_field=field,
        scope=f"Recent Oireachtas {kind}, narrowed to the {chamber} after retrieval because "
        "the source has no chamber filter.",
    )


def _fit(name: str, limit: int) -> str:
    if len(name) <= limit:
        return name
    return name[:limit].rsplit(" ", maxsplit=1)[0] or name[:limit]


def _clean_name(raw: str) -> str | None:
    tokens = [re.sub(r"['’]s$", "", t) for t in re.split(r"\s+", raw.strip()) if t]
    while tokens and tokens[0].strip(".,").casefold() in _LEAD_WORDS:
        tokens.pop(0)
    while tokens and tokens[-1].strip(".,'’").casefold() in _ROLE_WORDS:
        tokens.pop()
    while tokens and tokens[0].strip(".,'’").casefold() in _ROLE_WORDS:
        tokens.pop(0)
    if not 2 <= len(tokens) <= 4:
        return None
    if any(t.strip(".,'’").casefold() in _ROLE_WORDS for t in tokens):
        return None
    name = " ".join(tokens).strip(" ,.;:?!'’")
    return name if 2 <= len(name) <= 60 else None


def _name(text: str) -> str | None:
    for pattern in (_QUOTED, _NAMED, _ROLE_NAME):
        match = pattern.search(text)
        if match and (cleaned := _clean_name(match.group(1))):
            return cleaned
    for match in reversed(list(_CAP_RUN.finditer(text))):
        if cleaned := _clean_name(match.group(1)):
            return cleaned
    return None


def _explicit_name(text: str) -> bool:
    return bool(_QUOTED.search(text) or _NAMED.search(text) or _ROLE_NAME.search(text))


def _day(text: str) -> date | None:
    if match := _ISO.search(text):
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day)
        except ValueError:
            return None
    if match := _NAMED_DATE.search(text):
        month = _MONTHS[match.group(2).casefold()]
        try:
            return date(int(match.group(3)), month, int(match.group(1)))
        except ValueError:
            return None
    return None


def _term(text: str) -> int | None:
    match = _TERM.search(text)
    if not match:
        return None
    digits, word = match.group(1) or match.group(2) or match.group(3), match.group(4)
    return int(digits) if digits else _ORDINALS.get((word or "").casefold())


def _chamber(text: str) -> Literal["Dáil", "Seanad"] | None:
    lowered = text.casefold()
    lower = bool(re.search(r"\bd[áa]il\b|\btds?\b|teachta", lowered))
    upper = bool(re.search(r"\bseanad\b|\bsenators?\b", lowered))
    if lower != upper:
        return "Dáil" if lower else "Seanad"
    return None


def _asks(text: str) -> dict[str, bool]:
    return {
        "members": bool(_MEMBERS.search(text)),
        "votes": bool(_VOTES.search(text)),
        "bills": bool(_BILLS.search(text)),
    }


def _individual_vote(text: str) -> bool:
    return not _COLLECTIVE_VOTE.search(text) and bool(_NAMED_VOTE.search(text))


def _seat_requested(text: str) -> bool:
    """True when the member asked for is named by seat, not by name."""
    return bool(_SEAT.search(text) or re.search(r"\b(?:mp|msp|mep|td|member)\s+for\b", text, re.I))


def _jurisdictions(text: str) -> list[str]:
    found = [
        name
        for name, pattern in (
            ("ie", _IRELAND),
            ("ca", _CANADA),
            ("sco", _SCOTLAND),
            ("eu", _EU),
            ("uk", _UK),
            ("us", _US),
        )
        if pattern.search(text)
    ]
    if _US_ABBREV.search(text) and "us" not in found:
        found.append("us")
    if "sco" in found and set(found) <= {"sco", "uk"}:
        return ["sco"]
    if "ca" in found and set(found) <= {"ca", "uk"}:
        return ["ca"]
    return found


def _ireland(text: str, asks: dict[str, bool]) -> Route:
    chamber = _chamber(text)
    if asks["votes"]:
        if _day(text) is not None or _RELATIVE_DATE.search(text) or _SUBJECT.search(text):
            return _refuse(
                "Oireachtas divisions are listed most recent first; this source cannot filter "
                "them by date or subject."
            )
        if chamber:
            return _chamber_page("divisions.list", chamber, "house")
        return Route(
            calls=[call("ireland-oireachtas", "divisions.list", limit=SMALL)],
            scope="Most recent Oireachtas divisions with outcome and overall tallies.",
        )
    if asks["bills"]:
        if (
            _BILL_TITLE.search(text)
            or _SUBJECT.search(text)
            or _day(text) is not None
            or _YEAR.search(text)
        ):
            return _refuse(
                "Oireachtas bills are listed most recent first; a bill cannot be searched by "
                "title, number or year here."
            )
        return Route(
            calls=[call("ireland-oireachtas", "legislation.list", limit=SMALL)],
            scope="Most recent bills before the Houses of the Oireachtas.",
        )
    if _name(text) is not None or _seat_requested(text):
        return _refuse(_NO_NAME_FILTER)
    if chamber:
        return _chamber_page("members.list", chamber, "houses")
    return Route(
        calls=[call("ireland-oireachtas", "members.list", limit=SMALL)],
        scope="Recent Oireachtas member records with the houses each member sat in.",
    )


def _uk(text: str, asks: dict[str, bool]) -> Route:
    if asks["votes"] or asks["bills"]:
        return _refuse(
            "The registered UK Parliament source covers members only; no UK bill or division "
            "feed is registered."
        )
    identifier = _MEMBER_ID.search(text)
    if identifier and not _seat_requested(text):
        member_id = int(identifier.group(1))
        return Route(
            calls=[call("uk-parliament", "members.get", member_id=member_id)],
            subject=str(member_id),
            unique=True,
            scope=f"One UK Parliament member record (member {member_id}).",
        )
    if _seat_requested(text) and not _explicit_name(text):
        return _refuse(
            "The UK member search here matches names only, not constituencies or parties; name "
            "the member."
        )
    if name := _name(text):
        name = _fit(name, 100)
        return Route(
            calls=[call("uk-parliament", "members.search", name=name, limit=SMALL)],
            subject=name,
            scope=f"UK Parliament member search for {name}, with party, house and constituency.",
        )
    return Route(clarify="Which member: a full name, or the UK Parliament member ID?")


def _eu(text: str, asks: dict[str, bool]) -> Route:
    if asks["votes"] or asks["bills"]:
        return _refuse(
            "The European Parliament source here lists MEPs only; no bill or division feed is "
            "registered."
        )
    lowered = text.casefold()
    if _GEOGRAPHIC.search(text) or any(
        re.search(rf"\b{word}\b", lowered) for word in _EU_COUNTRIES
    ):
        return _refuse(
            "This MEP source cannot be filtered by member state or constituency; only a "
            "parliamentary term is available."
        )
    if _name(text) is not None:
        return _refuse(
            "This MEP source cannot be searched by name; it lists MEPs by parliamentary term."
        )
    number = _term(text)
    if number is None and _YEAR.search(text):
        return _refuse("This MEP source cannot filter by year; give the parliamentary term.")
    if number is not None and not 1 <= number <= 20:
        return _refuse("A parliamentary term is numbered between 1 and 20.")
    if number is None:
        return Route(
            calls=[call("eu-parliament", "meps.search", limit=SMALL)],
            scope="Members of the European Parliament as published on the EU open data portal.",
        )
    return Route(
        calls=[call("eu-parliament", "meps.search", limit=SMALL, parliamentary_term=number)],
        scope=f"Members of the European Parliament in parliamentary term {number}.",
    )


def _canada(text: str, asks: dict[str, bool]) -> Route:
    if asks["votes"]:
        if _SUBJECT.search(text) or _BILL_TITLE.search(text) or _RELATIVE_DATE.search(text):
            return _refuse(
                "Canadian divisions can be filtered by an explicit sitting date only, never by "
                "bill, subject, member or a relative period."
            )
        if day := _day(text):
            return Route(
                calls=[
                    call("canada-openparliament", "votes.list", date=day.isoformat(), limit=SMALL)
                ],
                scope=f"House of Commons divisions recorded on {day.isoformat()}.",
            )
        return Route(
            calls=[call("canada-openparliament", "votes.list", limit=SMALL)],
            scope="Most recent House of Commons of Canada divisions.",
        )
    if asks["bills"]:
        return _refuse(
            "The registered Canadian source lists divisions, not bills, so a bill cannot be "
            "identified or tracked here."
        )
    if _name(text) is not None or _GEOGRAPHIC.search(text) or _seat_requested(text):
        return _refuse(_NO_NAME_FILTER)
    return Route(
        calls=[call("canada-openparliament", "politicians.list", limit=SMALL)],
        scope="Members of the House of Commons of Canada as listed by openparliament.ca, with "
        "party and riding.",
    )


def _scotland(text: str, asks: dict[str, bool]) -> Route:
    if asks["votes"] or asks["bills"]:
        return _refuse(
            "The Scottish Parliament source here covers members only; no Scottish bill or "
            "division feed is registered."
        )
    name = _name(text)
    if name and not _seat_requested(text):
        name = _fit(name, 60)
        serving = not bool(re.search(r"\b(?:former|previous|ex-|left|no longer)\b", text, re.I))
        return Route(
            calls=[
                call(
                    "scotland-parliament",
                    "members.search",
                    query=name,
                    serving_only=serving,
                    limit=SMALL,
                )
            ],
            subject=name,
            scope=f"Scottish Parliament members matching {name}.",
        )
    if _seat_requested(text) or _GEOGRAPHIC.search(text):
        return _refuse(
            "The Scottish Parliament member search matches names only; the member list cannot "
            "be filtered by region or party."
        )
    return Route(clarify="Which MSP: a full name?")


_HANDLERS = {"ie": _ireland, "uk": _uk, "eu": _eu, "ca": _canada, "sco": _scotland}


def interpret(question: str) -> Route | None:
    """Return a route for a parliamentary members, votes or bills question."""
    text = question.strip()
    if not text or "://" in text or _OTHER_DOMAIN.search(text):
        return None
    asks = _asks(text)
    if not any(asks.values()):
        return None
    if re.search(r"\b(?:meps?|european parliament|european union)\b", text, re.I):
        return _eu(text, asks)
    found = _jurisdictions(text)
    if not found:
        if _UNCOVERED.search(text):
            return _refuse(_NO_COVERAGE)
        if _SENATE.search(text):
            return Route(
                clarify="Which senate: the Seanad of the Oireachtas (Ireland), the Senate of "
                "Canada, or the United States Senate?"
            )
        return Route(clarify=_WHICH) if _ANCHOR.search(text) else None
    if len(found) > 1:
        return Route(clarify=_WHICH)
    if found[0] == "us":
        return _refuse(_NO_US)
    if _PRIVATE.search(text) or _individual_vote(text):
        return _refuse(_NO_PRIVATE)
    return _HANDLERS[found[0]](text, asks)


__all__ = ["ChamberFilter", "interpret"]
