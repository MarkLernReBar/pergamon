"""One way to compare company names, for every source that a person asks by name.

Registers write one company in many ways: ``B. & F. MACHINE CO``, ``B & F Machine`` and
``B AND F MACHINE COMPANY``. Most portals can only look for letters. So a reader asks for every name
that can fit, with ``WantedName.sql`` or ``spellings``, and then ranks the replies here.

A rank says how near two names are. It never proves that two records are one company.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from itertools import accumulate, product, zip_longest
from os.path import commonprefix
from typing import Literal, TypeVar

Row = TypeVar("Row")
NameMatch = Literal["same", "same_but_ending_or_short_form", "starts_with", "holds_the_words"]
MATCHES: tuple[NameMatch, ...] = (
    "same",
    "same_but_ending_or_short_form",
    "starts_with",
    "holds_the_words",
)
CANDIDATE_NOTE = (
    "Names are compared without punctuation, legal endings and common short forms, such as Constr "
    "for Construction. name_match says how near each one is. A name is a candidate and no proof, "
    "so check the address or the number."
)

LEGAL_ENDING = re.compile(r"\b(LLC|LLP|LP|INC|CORP|CORPORATION|LTD|COMPANY|TRUST|BANK)\b")
FILLERS = frozenset(("THE", "OF"))
ENDINGS = frozenset(
    "INC INCORPORATED LLC LC LLP LP LTD LIMITED PARTNERSHIP CORP CORPORATION CO COMPANY PLLC PC NA "
    "JR SR".split()
)
_SHORT_FORMS = {"SAINT": "ST", "MOUNT": "MT", "FORT": "FT"}
# Each group holds the spellings of one word. The first one stands for all of them.
_SAME_WORDS = tuple(
    group.split()
    for group in (
        "INC INCORPORATED",
        "CORP CORPORATION",
        "LTD LIMITED",
        "CO COMPANY",
        "BROTHERS BROS",
        "CONSTRUCTION CONSTR CONST CONSTRUCT CONSTRN",
        "CONTRACTING CONTRACTORS CONTRACTOR CONTR CONTRS",
        "BUILDERS BUILDER BLDRS BLDR",
        "MANUFACTURING MFG MFRG MANUFACTURERS MANUFACTURER MFR MFRS",
        "SERVICES SERVICE SVC SVCS SERV SRVC SRVCS",
        "ENGINEERING ENGR ENGRG ENGINEERS",
        "ELECTRIC ELECTRICAL ELEC ELECT",
        "MECHANICAL MECH",
        "MACHINE MACH",
        "PLUMBING PLBG PLMBG",
        "HEATING HTG",
        "EQUIPMENT EQUIP EQPT",
        "ENTERPRISES ENTERPRISE ENTERPR",
        "INDUSTRIES INDUSTRY INDUS",
        "INTERNATIONAL INTL",
        "NATIONAL NATL",
        "TRANSPORTATION TRANSPORT TRANSP",
        "DISTRIBUTING DISTRIBUTORS DISTRIBUTOR DISTRIBUTION DISTR",
        "MANAGEMENT MGMT MGT",
        "MAINTENANCE MAINT",
        "PROPERTIES PROPERTY PROPS",
        "PRODUCTS PRODUCT PRODS",
        "DEVELOPMENT DEVELOPERS DEVEL",
        "ASSOCIATES ASSOC ASSOCS",
        "ASSOCIATION ASSN",
        "GROUP GRP",
        "CENTER CENTRE CTR CENTERS CTRS",
        "HOSPITAL HOSP HOSPITALS",
        "HEALTH HLTH",
        "UNIVERSITY UNIV",
        "SYSTEMS SYSTEM SYS",
        "TECHNOLOGIES TECHNOLOGY",
        "FIRST 1ST",
        "SECOND 2ND",
        "THIRD 3RD",
    )
)
_FULL = {word: group[0] for group in _SAME_WORDS for word in group}
# Every spelling of a word, for each of its spellings.
SAME_WORD = {word: frozenset(group) for group in _SAME_WORDS for word in group}
_GROUPS = {group[0]: group for group in _SAME_WORDS}
# The two spellings that names use most, for a source that has to be asked for each one. The other
# short forms are too rare to spend a search on.
_COMMON = (
    "CO BROTHERS CONSTRUCTION CONTRACTING MANUFACTURING SERVICES ENGINEERING ELECTRIC EQUIPMENT "
    "ENTERPRISES INTERNATIONAL NATIONAL TRANSPORTATION MANAGEMENT ASSOCIATES ASSOCIATION"
).split()
_SWAPS = {
    word: group[1] if word == group[0] else group[0]
    for group in map(_GROUPS.__getitem__, _COMMON)
    for word in group
}
_SQL_WORDS = 6


def fold(text: str) -> str:
    """Capitals without accents."""
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).upper()


def name_words(text: str) -> list[str]:
    """Split a name so that O'Brien, L.L.C., M & T and Saint read the same however typed."""
    words: list[str] = []
    after_letter = False
    text = re.sub(r"['\u2019`.\ufffd]", "", fold(text))
    text = re.sub(r"\b([A-Z]{1,2}) ?& ?(?=[A-Z]\b)", r"\1", text)  # AT&T and M & T
    for word in re.findall(r"[A-Z0-9]+", text):
        letter = len(word) == 1 and word.isalpha()
        if word == "AND":
            continue
        if letter and after_letter:
            words[-1] += word
        else:
            words.append(_SHORT_FORMS.get(word, word))
        after_letter = letter
    return words


def full_words(words: Iterable[str]) -> list[str]:
    """The same words with BROS, CONSTR, MFG and other short forms written out."""
    return [_FULL.get(word, word) for word in words]


def name_joins(words: Sequence[str], *, person: bool) -> dict[str, Sequence[str]]:
    """Neighbours that may be written as one word, as in HEALTH CARE, U HAUL and A 1.

    In the name of a person a single letter stays apart, so Robert A is not Roberta. O BRIEN and
    D ANGELO are the exception.
    """
    apart = person and not LEGAL_ENDING.search(" ".join(words))
    runs = [words[i : i + size] for size in (2, 3) for i in range(len(words) - size + 1)]
    return {
        "".join(run): run
        for run in runs
        if not apart
        or run[0] in ("O", "D", "L")
        or not any(len(word) == 1 and word.isalpha() for word in run)
    }


def core_words(words: Sequence[str]) -> list[str]:
    """The words that tell a name apart, without fillers and the legal ending."""
    kept = [word for word in words if word not in FILLERS] or [*words]
    while len(kept) > 1 and kept[-1] in ENDINGS:
        kept.pop()
    return kept


# Marks that a name can hold inside a word, as in A/C, U-HAUL and O'BRIEN. The portal writes the
# last one where it lost a curly apostrophe or an accented letter.
_MARKS = " .'&-/,()+\"`\u2019\ufffd"


def sql_text(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def sql_letters(column: str) -> str:
    """The column in capitals without spaces, marks and AND."""
    out = f"replace(upper({column}),' AND ','')"
    for mark in _MARKS:
        out = f"replace({out},{sql_text(mark)},'')"
    return out


def spelled(word: str) -> list[str]:
    """Letters to look for, so that each way to write the word is found. CONST finds CONSTR too."""
    long = {short: word for word, short in _SHORT_FORMS.items()}
    forms = [word, *_GROUPS.get(_FULL.get(word, word), ())]
    if word in long:
        forms.append(long[word])
    forms = list(dict.fromkeys(forms))
    return [one for one in forms if not any(other != one and other in one for other in forms)]


class WantedName:
    """The words of a typed name. ``person`` needs whole words and skips middle initials."""

    def __init__(self, text: str, *, person: bool = False) -> None:
        self.typed = name_words(text)
        self.core = core_words(self.typed)
        long = [word for word in self.core if len(word) > 1]
        self.words = long if person and len(long) > 1 else self.core
        self.person = person
        self.joined = name_joins(self.typed, person=person)

    def rank(self, name: str) -> int | None:
        """How near a name is: 0 the same, 1 but for its ending, 2 starts so, 3 holds the words.

        A short form such as BROS for BROTHERS counts like another ending. None means that a word
        is missing.
        """
        words = name_words(name)
        have = {*words, *name_joins(words, person=self.person)}
        full = set() if self.person else {*full_words(words)}
        starts = [word for word in words if word not in ENDINGS]
        if not all(
            word in have
            or any(word in run and joined in have for joined, run in self.joined.items())
            or (not self.person and word + "S" in have)
            or (not self.person and len(word) > 3 and any(w.startswith(word) for w in starts))
            or _FULL.get(word, word) in full
            for word in self.words
        ):
            return None
        if "".join(words) == "".join(self.typed):
            return 0
        core, typed = core_words(words), self.core
        if not self.person:
            core, typed = full_words(core), full_words(typed)
        if core and "".join(core) == "".join(typed):
            return 1
        return 2 if "".join(typed) in accumulate(core) else 3

    def starts(self) -> list[list[str]]:
        """For each word the ways it can start in a text of words with one space between them.

        A way that ends with a space has to be a whole word. Initials can stand apart, so BF is
        also B F and B AND F.
        """
        out = []
        for word in self.words:
            forms = [form if len(form) > 3 else f"{form} " for form in spelled(word)]
            if re.fullmatch("[A-Z]{2,3}", word):
                forms += [f"{' '.join(word)} ", f"{' AND '.join((word[:-1], word[-1]))} "]
            forms += [joined for joined, run in self.joined.items() if word in run]
            out.append(list(dict.fromkeys(forms)))
        return out

    def stems(self, *, most: int = 3) -> list[str]:
        """The letters that every spelling of a word shares, for a source that finds letters only.

        BROS and BROTHERS share BRO. Initials are left out where another word can find the name.
        Read the rows with all of them, then keep those that ``rank`` accepts.
        """
        stems = {
            commonprefix(list(spelled(word)))
            for word in self.words
            if word.isalpha() or not self.words[1:]
        }
        long = sorted((stem for stem in stems if len(stem) > 2), key=lambda one: (-len(one), one))
        return long[:most] or [max(self.words, key=len, default="")[:1]]

    def match(self, *names: str | None) -> NameMatch | None:
        """The rank of the nearest of these names, as a word."""
        ranks = [rank for name in names if name and (rank := self.rank(name)) is not None]
        return MATCHES[min(ranks)] if ranks else None

    def label(self, *names: str | None) -> str:
        """The match of a row that the source itself found, which can be looser than ours."""
        return self.match(*names) or "loose"

    def sql(self, *columns: str) -> str:
        """Every name with these letters. It finds too many, and ``rank`` drops those.

        With several columns one of them has to hold all the words.
        """
        words = sorted(self.words, key=len, reverse=True)[:_SQL_WORDS]
        fits = [
            " and ".join(
                "(" + " or ".join(f"{letters} like '%{form}%'" for form in spelled(word)) + ")"
                for word in words
            )
            for letters in map(sql_letters, columns)
        ]
        return fits[0] if len(fits) == 1 else f"({' or '.join(f'({fit})' for fit in fits)})"


def fitting(
    text: str, rows: Iterable[Row], names: Callable[[Row], Iterable[str | None]]
) -> list[tuple[int, Row]]:
    """The rows whose name holds the typed words, each with the rank of its nearest name.

    Only when there is none, rows that hold the letters in a row count, with rank 4.
    """
    wanted = WantedName(text)
    if not wanted.typed:
        return []
    stems, letters = wanted.stems(), _letters(text)
    near: list[tuple[int, Row]] = []
    loose: list[tuple[int, Row]] = []
    for row in rows:
        ranks = []
        for name in filter(None, names(row)):
            held = _letters(name)
            # Most names lack the letters, and a rank takes ten times as long.
            if all(stem in held for stem in stems) and (rank := wanted.rank(name)) is not None:
                ranks.append(rank)
            elif letters in held:
                ranks.append(len(MATCHES))
        if ranks:
            best = min(ranks)
            (near if best < len(MATCHES) else loose).append((best, row))
    return near or loose


def _letters(name: str) -> str:
    text = name.upper() if name.isascii() else fold(name)
    return re.sub(r"[^A-Z0-9]", "", text)


# Initials that open a name, as in J. B. HUNT, J.B. HUNT, J B HUNT, JB HUNT and ABC SUPPLY.
_INITIALS = re.compile(
    r"((?:[A-Z]\. ?){2,3}|(?:[A-Z] ){2,3}|[A-Z]{2} |[B-DF-HJ-NP-TV-Z]{3} |ABC )\s*(?=\w)"
)
_SHORT_WORDS = frozenset(f"{word} " for word in "ST MT FT EL LA DE LE AL ED MY NO DR MR".split())


def bare_name(name: str) -> str:
    """The name in capitals without its legal ending, a leading THE and loose marks."""
    words = " ".join(re.sub(r"[,\"]", " ", fold(name).replace("\u2019", "'")).split()).split(" ")
    while len(words) > 1 and words[0] == "THE":
        words.pop(0)
    while len(words) > 1 and (
        words[-1].replace(".", "") in ENDINGS or not re.search(r"\w", words[-1])
    ):
        words.pop()
    return " ".join(words)


def swapped(words: Sequence[str]) -> list[str]:
    """The words with their long and short forms, the fewest changes first and at most eight."""
    choices = [[word, _SWAPS[word]] if word in _SWAPS else [word] for word in words[:8]]
    found = [(*chosen, *words[8:]) for chosen in product(*choices)]
    found.sort(key=lambda chosen: sum(a != b for a, b in zip(chosen, words, strict=True)))
    return [" ".join(chosen) for chosen in found[:8]]


_PAIR = re.compile(r"(?<!\S)([A-Z])\.? ?(?:&|\bAND\b) ?([A-Z])\.?(?!\S)")
_DOTTED = re.compile(r"(?<!\S)([A-Z](?:[. ]+[A-Z]){1,3})\.?(?!\S)")


def word_choices(name: str) -> list[list[str]]:
    """Each word of a name with its usual spellings, for a source that finds parts of a name.

    B. & F. is one word with four spellings, BROS also stands for BROTHERS, and AND and a legal
    ending are left out because a register writes them in too many ways.
    """
    plain = " ".join(re.sub(r'[,"]', " ", name.upper().replace("\u2019", "'")).split())
    held: list[list[str]] = []

    def keep(letters: str, joined: bool) -> str:
        first, last = letters[0], letters[1:]
        held.append(
            [f"{first} & {last}", f"{first}&{last}", f"{first} AND {last}", f"{first}. & {last}"]
            if joined
            else [letters, " ".join(letters), ".".join(letters)]
        )
        return f" \x00{len(held) - 1} "

    plain = _PAIR.sub(lambda found: keep(found[1] + found[2], True), plain)
    plain = _DOTTED.sub(lambda found: keep("".join(re.findall("[A-Z]", found[1])), False), plain)
    words = [word for word in plain.split() if word not in ("&", "AND")] or plain.split()
    while len(words) > 1 and re.sub(r"\W", "", words[-1]) in ENDINGS - {"JR", "SR"}:
        words.pop()
    choices = []
    for word in words:
        if word.startswith("\x00"):
            choices.append(held[int(word[1:])])
            continue
        word = word.rstrip(".") or word
        known = [word, _FULL.get(word, word), _SWAPS.get(word, word)]
        short = [one for one in dict.fromkeys(known) if one]
        choices.append(
            [one for one in short if not any(other != one and other in one for other in short)]
        )
    return choices


def spellings(name: str, *, most: int = 10) -> list[str]:
    """The usual ways to write one name, for a source that matches letters exactly.

    The typed name comes first. Then come its initials with and without dots, & and AND, and last
    the long and short forms of its words. Legal endings stay as they are, except CO and COMPANY.
    """
    typed = " ".join(name.split())
    plain = " ".join(re.sub(r"[,\"]", " ", fold(typed).replace("\u2019", "'")).split())
    pair = re.compile(r"\b([A-Z])\.? ?(?:&|\bAND\b) ?([A-Z])\b\.?")
    bases = [plain]
    if pair.search(plain):
        bases += [pair.sub(rf"\1{sign}\2", plain) for sign in (" & ", "&", " AND ")]
    elif re.search(r"&|\bAND\b", plain):
        bases += [" ".join(re.sub(r"&| AND ", sign, plain).split()) for sign in (" & ", " AND ")]
    elif (initials := _INITIALS.match(plain)) and initials[1] not in _SHORT_WORDS:
        letters = re.findall("[A-Z]", initials[1])
        rest = plain[initials.end() :]
        bases += [
            f"{start} {rest}"
            for start in (
                "".join(f"{one}." for one in letters),
                " ".join(f"{one}." for one in letters),
                "".join(letters),
                " ".join(letters),
            )
        ]
        bases.append(f"{''.join(letters)}{rest}")  # JP MORGAN is also JPMORGAN.
    if "'" in plain:
        bases.append(plain.replace("'", ""))
    found = [[typed]]
    for base in dict.fromkeys(bases):
        words = [word[:-1] if re.fullmatch(r"\w{2,}\.", word) else word for word in base.split()]
        found.append(swapped(words))
    # Every base as it is, then every base with one other word.
    out = [name for turn in zip_longest(*found) for name in turn if name]
    unique: dict[str, str] = {}
    for one in out:
        unique.setdefault(one.upper(), one)
    return [*unique.values()][:most]
