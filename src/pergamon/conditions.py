"""Find the limits in a question, so a plan can name the ones that its source does not apply."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from pergamon.banks import US_STATES

_NUMBER = (
    r"(?:\d[\d,.]*\+?|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty|thirty"
    r"|forty|fifty|(?:a |one )?hundred|(?:a|one)(?= (?:thou|[mb]illi|trilli)))"
)
# $5M is 5 million. A letter behind a space is another word, as in "above 3000 m".
_UNIT = r"(?i:k|thousand|million|billion|trillion|(?<! )(?:mm?|bn?))"
_COUNTED_THING = (
    # 8 Mile Road, 1500 Van Ness Ave and 100 Office Park Dr are places.
    r"(?:trucks?|vans|van(?! (?:Ness|Nuys|Buren|(?-i:[A-Z])))|vehicles?|buses|drivers?|employees?"
    r"|staff|people|workers?|locations?|stores?|offices?(?! (?:park|way|center|plaza))|years?"
    r"|stars?|reviews?|miles|miles? radius|units?|homes?|crews?|million|billion)"
)
# What a caller can add behind a place, as in "in Dayton, OH with at least 20 trucks". Only words
# that are clearly a condition count. Anything else stays a part of the place.
_BEHIND_PLACE = re.compile(
    r"(?<=[^\s,;(-])(?:[\s,;(]|(?<=\s)- )+"
    r"(?:(?:and|but|not|no|no longer|still|now|currently|actively|is|are|preferably|ideally|highly"
    r"|top|best|well|fully|family|locally|independently|privately|newly|recently|wom[ae]n"
    r"|veteran|minority) )*"
    r"(?:(?:with(?:out|in)?|that|who|which|whose|where the|having|hiring|using|employing|offering"
    r"|running(?! (?:springs|water))|if|unless"
    r"|specializing|founded|established|opened|started|since|licensed|certified|accredited"
    r"|rated|owned|except|excluding|in business|open (?:on|now|at|until|late|24)|at (?:least|most)"
    r"|(?:more|less|fewer) than|\w+-owned)\b"
    r"|(?:in an? )?(?:(?:over|under|up to|around|about|near|between|from|a minimum of|minimum) "
    r"|[<>]=? ?)?"
    rf"(?:\$\d|{_NUMBER}(?: ?(?:to|and|-|\u2013) ?{_NUMBER})?"
    rf"(?: (?:or (?:more|fewer|less)|plus))? {_COUNTED_THING}\b)"
    r"|(?:in an? )?\d+-mile radius\b"
    r"|(?:over|under|up to|[<>]=?) ?\$?\d)",
    re.IGNORECASE,
)
_WANTED = re.compile(
    r"\W*(?:with|including|and)(?: (?:the|their|and|or|a|company|business|contact|phone|email"
    r"|e-mail|web ?site|address|street|owner|name|number|detail|info(?:rmation)?|url)"
    r"s?(?:es)?,?)+\W*",
    re.IGNORECASE,
)

# "with over $5M in revenue in Dayton, OH" has its place behind the second "in".
# Business Loop 70 with its capital letter is a place, and so is "business park, dayton, oh".
IN_PLACE = r" in (?!(?-i:annual|assets|business|funding|revenue|sales)\b(?:.* in |[^,]*$))"

MONTHS = {
    name: number
    for number, name in enumerate(
        "january february march april may june july august september october november "
        "december".split(),
        start=1,
    )
}
MONTHS.update({name[:3]: number for name, number in MONTHS.items()})
_MONTH = f"(?:{'|'.join(sorted(map(str.title, MONTHS), key=len, reverse=True))}|Sept)"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_YEAR = r"(?:19|20)\d\d"
_SINCE = (
    rf"(?:since|after|before) (?:(?:{_DAY} )?{_MONTH}(?: {_DAY}\b)?(?:,? {_YEAR})?"
    rf"|{_YEAR}(?:-\d\d){{0,2}})\b"
)
_COMPARED = (
    r"(?:(?:at (?:least|most)"
    r"|(?:no )?(?:more|less|fewer|greater|larger|bigger|higher|lower|older|newer) than"
    r"|over|under|above|below|up to|within|exceeding|a minimum of|minimum) |[<>]=? ?)"
)
# No unit and no space means that the number goes on, as in "the bridge over 5th street".
_AMOUNT = rf"[$€£]?{_NUMBER}(?: ?(?:{_UNIT}|percent|%))?(?![.,]?\w)"
_RANGE = rf"(?:between {_NUMBER} and |(?:from )?{_NUMBER}(?: to |-|\u2013)){_NUMBER}"
_HAS = r"(?:with|have|has|having|runs?|running|operates?|operating|owns?|owning|employs?|employing)"
_LEFT_OUT = r"(?:without|excluding|except(?: for)?|other than)"
# A company name can hold any word of a condition, as in "Doctors Without Borders", so only words
# in lower case are taken off it.
_BEHIND_NAME = re.compile(
    rf"(?<![\s,(])[\s,(]+(?:(?:that|which|who|{_HAS}) )+(?:{_COMPARED}{_AMOUNT}|{_RANGE}\b"
    # Room with 2 Views is a name, so a bare number has to count something that is looked for.
    rf"|[$€£]{_AMOUNT}|{_NUMBER}(?: ?(?:{_UNIT}|percent|%)(?![.,]?\w)"
    rf"|(?: or (?:more|fewer|less)| plus)?(?: [a-z][a-z-]*){{0,2}} {_COUNTED_THING}\b)).*$"
    rf"|(?<![\s,(])[\s,(]+{_COMPARED}{_AMOUNT}.*$"
)
# Without a date or a count only these things make a condition. "Coffee with a cause" and "Toys
# without tears" are names.
_LOOKED_FOR = (
    r"(?:web ?site|phone(?: number)?|e-?mail(?: address)?|licen[cs](?:e|ed|es)|permits?"
    r"|insur(?:ance|ed)|reviews?|hiring)\b"
)
_WORDS_BEHIND_NAME = re.compile(
    rf"(?<![\s,(])[\s,(]+(?:(?:in business )?{_SINCE}"
    rf"|{_LEFT_OUT} (?:(?:an?|any|the) )?{_LOOKED_FOR}"
    rf"|(?:with|(?:that|which|who) (?:is|are|has|have)) (?:(?:an?|no|not) )?{_LOOKED_FOR})[^A-Z]*$"
)
_NEXT_PART = (
    r"(?:and|or|but|in|on|at|for|from|to|by|of|that|which|who|with|the|is|are|has|have|did|does"
    r"|do|as|since|after|before|without|excluding|except)\b"
)
_LIMIT = (
    rf"(?<![^\s(,;])(?:(?:{_HAS} )?(?:"
    rf"{_COMPARED}{_AMOUNT}(?![-\d]*\d)(?: (?!{_NEXT_PART})[A-Za-z][\w-]*){{0,2}}"
    rf"|(?:{_RANGE}|{_NUMBER}(?: or (?:more|fewer|less)| plus)) {_COUNTED_THING}\b)"
    rf"|{_HAS} {_NUMBER}(?: ?{_UNIT})? {_COUNTED_THING}\b|{_SINCE}"
    rf"|{_LEFT_OUT} (?:an? |the )?[^\s,;?!()]+(?: (?!{_NEXT_PART})[^\s,;?!()]+){{0,3}})"
)
# A capital letter opens a name, as in "Over 40 Truck Repair", if the text has both cases.
_LIMITS = {False: re.compile(_LIMIT), True: re.compile(_LIMIT, re.IGNORECASE)}
_OPENING = re.compile(r"^[A-Z](?=[a-z]* (?:[$€£]?\d\S* )?[a-z])")
_QUOTED = re.compile(r"(?<!\w)(?:'.+?'|\".+?\"|\u2018.+?\u2019|\u201c.+?\u201d)(?!\w)")
_PLACE = re.compile(
    rf"\b(?:in|near|around) (?:(?:FY ?|(?:Fiscal|Funding) Year ){_YEAR}\b"
    rf"|{_MONTH}(?: {_YEAR})?\b(?! [A-Z])|[A-Z][\w'’-]+(?:,? [A-Z][\w'’-]+){{0,4}})"
)

_WORTH = dict(two=2, three=3, four=4, five=5, six=6, seven=7, eight=8, nine=9, ten=10, twelve=12)
_WORTH |= dict(fifteen=15, twenty=20, thirty=30, forty=40, fifty=50, hundred=100, a=1, one=1)
_SIZE = {"k": 10**3, "thousand": 10**3, "m": 10**6, "mm": 10**6, "million": 10**6}
_SIZE |= {"b": 10**9, "bn": 10**9, "billion": 10**9, "trillion": 10**12}
_PAGE_SIZE = {"limit", "count", "page", "page_size", "per_page", "offset", "max_records"}
_FIGURE = re.compile(rf"(?<![\w.])({_NUMBER})(?: ?({_UNIT})\b)?", re.IGNORECASE)
_DATED = re.compile(
    r"(?:since|after|before) "
    rf"|(?:in|near|around) (?:FY|Fiscal|Funding|{_MONTH}(?: {_YEAR})?$)",
    re.IGNORECASE,
)
_STAMP = re.compile(r"(?<!\d)\d{4}-\d\d(?:-\d\d(?:T[\d:.]*\d)?)?(?!\d)")
_AT_MOST = re.compile(
    r"\b(?:at most|(?<!no )(?:less|fewer|lower) than|under|below|up to|or (?:less|fewer)"
    r"|no (?:more|greater|larger|bigger|higher) than)\b|<",
    re.IGNORECASE,
)
_AT_LEAST = re.compile(
    r"\b(?:at least|than|over|above|exceeding|minimum|or more|plus)\b|>", re.IGNORECASE
)


def _figures(text: str) -> set[float]:
    found = set()
    for number, size in _FIGURE.findall(text):
        plain = number.casefold().split()[-1].rstrip("+.,").replace(",", "")
        if plain in _WORTH or re.fullmatch(r"\d+(?:\.\d+)?", plain):
            found.add(float(_WORTH.get(plain) or plain) * _SIZE.get(size.casefold(), 1))
    return found


def _dates(text: str) -> set[float]:
    """The figures of a text. FY2026 counts as 2026, and January and the 01 in 2026-01-20 as 101."""
    month = re.compile(rf"\b{_MONTH}\b", re.IGNORECASE)
    text = month.sub(lambda one: str(100 + MONTHS[one[0][:3].casefold()]), text)
    text = re.sub(r"\b(\d{4})-(\d\d)\b", lambda one: f"{one[1]} {100 + int(one[2])} ", text)
    return _figures(re.sub(r"\bFY(?=\d)", "", text))


def _words(text: str) -> list[str]:
    """The words of a phrase without the one that opens it, a state by its code."""
    text = text.casefold()
    for name in sorted(US_STATES, key=len, reverse=True):
        text = re.sub(rf"\b{name}\b", US_STATES[name].casefold(), text)
    return re.findall(r"\w{2,}", text)[1:]


def _held(phrase: str, inputs: Mapping[str, object]) -> bool:
    # A maximum of 20 does not hold "at least 20".
    other = "min" if _AT_MOST.search(phrase) else "max" if _AT_LEAST.search(phrase) else None
    text = json.dumps(_content(inputs, other), ensure_ascii=False, default=str)
    if _DATED.match(phrase):
        return _dates(phrase) <= _dates(text)
    if figures := _figures(phrase):
        # The day in 2026-01-20 is not 20 trucks.
        return figures <= _figures(_STAMP.sub(" ", text))
    return set(_words(phrase)) <= set(re.findall(r"\w+", text.casefold()))


def _content(value: object, other: str | None) -> object:
    """Inputs without the size of a page, so that a limit of 20 rows is not taken for 20 trucks."""
    if isinstance(value, Mapping):
        return [
            [key, _content(one, other)]
            for key, one in value.items()
            if key not in _PAGE_SIZE
            and one is not None
            and not (other and re.match(rf"{other}(?:imum)?_", str(key)))
        ]
    return [_content(one, other) for one in value] if isinstance(value, (list, tuple)) else value


def not_applied(question: str, inputs: Mapping[str, object], *, places: bool = False) -> list[str]:
    """The limits of a question that no input holds. With ``places`` a place is one too.

    It knows a compared number, a range or number of common things such as trucks and employees,
    a date behind since, after or before, and what follows without, excluding or except. Other
    words can be a clue to the subject, so they are not named, and neither is what stands in
    quotes or opens with a capital letter like a name.
    A month in small letters is not known. A search text that has the words of a
    limit counts as holding it. So an empty list is no proof that the whole question is applied.
    """
    quoted = [one.span() for one in _QUOTED.finditer(question)]
    text = _OPENING.sub(lambda one: one[0].lower(), question)
    limits = _LIMITS[question.isupper() or question.islower()].finditer(text)
    found = [
        *(one for one in limits if not any(a <= one.start() < b for a, b in quoted)),
        *(_PLACE.finditer(question) if places else ()),
    ]
    phrases = [one[0].strip(" .'\"") for one in sorted(found, key=lambda one: one.start())]
    return list(dict.fromkeys(one for one in phrases if not _held(one, inputs)))


def split_place(text: str) -> tuple[str, str]:
    """A place and the condition behind it. A wanted field, such as a phone, is no condition."""
    text = text.strip()
    found = _BEHIND_PLACE.search(text)
    if not found:
        return text, ""
    rest = text[found.start() :]
    return text[: found.start()], "" if _WANTED.fullmatch(rest) else rest.strip(" ,.;()-")


def split_name(text: str) -> tuple[str, str]:
    """A company or category and the condition behind it."""
    count, words = _BEHIND_NAME.search(text), _WORDS_BEHIND_NAME.search(text)
    if words and text[: words.start()].islower():
        words = None
    quoted = [one.span() for one in _QUOTED.finditer(text)]
    starts = [one.start() for one in (count, words) if one]
    starts = [at for at in starts if not any(a <= at < b for a, b in quoted)]
    if not starts:
        return text, ""
    end = min(starts)
    rest = text[end:]
    return text[:end], "" if _WANTED.fullmatch(rest) else rest.strip(" ,()")
