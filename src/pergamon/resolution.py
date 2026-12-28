"""Conservative pairwise resolution of legal-operator records.

The resolver answers one question only: do two records describe the same legal
operator?  It is deliberately narrow.  A ``match`` requires either a shared
authoritative identifier whose values agree, or (without a shared identifier)
an equivalent normalized name plus a corroborating full street address with a
common locality or jurisdiction.  Shared addresses, license numbers, website
domains, and trade names are never sufficient on their own.

Limitations (by design, not data quality):

* Resolution is pairwise; there is no transitive closure.  ``A ~ B`` and
  ``B ~ C`` do not imply ``A ~ C`` when identifiers conflict.
* The ``name`` field is treated as the legal name.  A recognized legal form is
  compared exactly after authority-independent spelling normalization.  That
  normalization covers accent folding, German umlaut-to-digraph transliteration
  and common French, German and Dutch connectives
  for ``&``, a leading English, French, or Dutch definite article, Saint
  abbreviated as ``St.``, a written ordinal against its digit form, apostrophe
  and detached single-letter boundaries, and legal forms written out or
  abbreviated.  It never equates different letter sequences, different name
  parts around a connective, or different legal forms.  A name
  without a recognized form is treated as an unasserted form: without a common
  identifier it can match only by exact normalized name plus full address; with
  a common identifier a one-sided form is allowed.  The resolver cannot
  distinguish a trade name from an incomplete legal name, and an empty name is
  only treated as non-contradictory when a shared identifier agrees.
* Address parsing is a conservative free-form heuristic.  It recognizes common
  US, Canadian, Brazilian, and French postal formats together with common
  street, direction, unit, state, and province abbreviations.  PO boxes, rural
  routes, intersections, and unusual international formats normally fail the
  full-address test and return ``unresolved`` rather than a fabricated match.
* Identifiers are normalized only inside their own authority.  LEI, SIREN, and
  CNPJ values are shape/checksum checked; EIN, UEI, bank certificate, and
  Chicago account values are shape checked only.  No registry lookup is made.
  A shared identifier is treated as authoritative unless another shared
  authority conflicts or both records assert incompatible legal names/forms.
  Conflicting domestic registration numbers with a failed checksum require review.
  Norwegian organisation numbers (``orgnr``) are modulus-11 checked; US DOT
  numbers (``usdot``) are shape checked only.  Two different US DOT numbers are
  treated as two registrations, so a shared name and address do not merge them;
  a carrier that holds duplicate registrations will therefore not match.
  ``fdic_cert`` is read as the bank certificate.  Street ordinals ("3rd",
  "Third", "8") agree when the street names otherwise agree.
* Addresses are establishment evidence, not legal identity.  A shared address
  does not match different legal names, and a matching identifier can survive
  different establishment addresses.  Jurisdiction matching recognizes common
  US states, Canadian provinces, Brazilian states, and country names; unknown
  jurisdiction text must match literally.

No probabilities are produced: every result names the evidence used.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["EntityInput", "Resolution", "compare", "normalize_cnpj"]

Status = Literal["match", "different", "unresolved"]
_NameRelation = Literal[
    "equal",
    "one_sided_form",
    "form_overlap",
    "form_conflict",
    "core_conflict",
    "unknown",
]
_AddressRelation = Literal["match", "mismatch", "insufficient"]


class EntityInput(BaseModel):
    """A single operator record supplied by a caller."""

    model_config = ConfigDict(extra="forbid")

    name: str
    address: str | None = None
    jurisdiction: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)


class Resolution(BaseModel):
    """Typed comparison result.  ``reason`` names the evidence basis."""

    model_config = ConfigDict(extra="forbid")

    status: Status
    reason: str


# ---------------------------------------------------------------------------
# Text folding
# ---------------------------------------------------------------------------

_APOSTROPHES = "'\u2018\u2019`\u00b4"

# German transliteration of umlauts and sharp s.  A name written with the
# diacritic and the same name written with its official digraph are the same
# spelling; a name written with neither is a different spelling and is left
# distinct.
_UMLAUT_DIGRAPHS = str.maketrans(
    {
        "\u00e4": "ae",
        "\u00f6": "oe",
        "\u00fc": "ue",
        "\u00df": "ss",
        "\u00c4": "AE",
        "\u00d6": "OE",
        "\u00dc": "UE",
    }
)

# Conjunctions that join name parts in German and Dutch.  They are rendered
# as the English connective so that "& Co.", "und Co.", and "en Co." agree.
# Only sentence-level connectives are listed; a lone letter such as "u." is
# not one, because it collides with initials and single-letter trade names.
_NAME_CONJUNCTIONS = frozenset({"und", "en"})

# Leading definite articles in English, French, and Dutch.  German articles
# are deliberately absent: "die" is an ordinary English word that appears at
# the start of real trade names (die cutting, die casting).
_LEADING_ARTICLES = frozenset({"the", "de", "het", "le", "la", "les"})

# A leading article is kept when it opens a fixed compound such as the Dutch
# surname particle "De La ...", where dropping it would merge a different
# family name.
_ARTICLE_COMPOUNDS = frozenset(
    {"de", "het", "le", "la", "les", "der", "den", "van", "von", "du", "des"}
)

# Written ordinals used in street-derived trade names, rendered as the digit
# form so "First Street" and "1st Street" agree.
_ORDINAL_WORDS: dict[str, str] = {
    "first": "1st",
    "second": "2nd",
    "third": "3rd",
    "fourth": "4th",
    "fifth": "5th",
    "sixth": "6th",
    "seventh": "7th",
    "eighth": "8th",
    "ninth": "9th",
    "tenth": "10th",
    "eleventh": "11th",
    "twelfth": "12th",
    "twentieth": "20th",
}


def _fold(text: str, *, ampersand_as_and: bool, umlaut_as_digraph: bool = False) -> str:
    """Accent-fold, case-fold, and reduce punctuation to token separators."""

    if umlaut_as_digraph:
        text = text.translate(_UMLAUT_DIGRAPHS)
    folded = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = re.sub(r"(?<=[^\W\d_])\.(?=[^\W\d_])", "", folded)
    folded = folded.casefold()
    if ampersand_as_and:
        folded = folded.replace("&", " and ")
    for apostrophe in _APOSTROPHES:
        folded = folded.replace(apostrophe, "")
    folded = re.sub(r"[^\w\s]", " ", folded, flags=re.UNICODE)
    folded = folded.replace("_", " ")
    tokens = folded.split()
    if ampersand_as_and:
        tokens = ["and" if token in _NAME_CONJUNCTIONS else token for token in tokens]
    return " ".join(tokens)


# ---------------------------------------------------------------------------
# Legal names
# ---------------------------------------------------------------------------

# Longest phrases must be attempted first so "professional limited liability
# company" does not leave "professional" behind as part of the core name.
_LEGAL_MULTI: tuple[tuple[tuple[str, ...], str], ...] = (
    (("professional", "limited", "liability", "company"), "pllc"),
    (("professional", "limited", "liability", "partnership"), "pllp"),
    (("limited", "liability", "company"), "llc"),
    (("limited", "liability", "co"), "llc"),
    (("limited", "liability", "partnership"), "llp"),
    (("limited", "partnership"), "lp"),
    (("professional", "corporation"), "pc"),
    (("professional", "association"), "pa"),
    (("public", "limited", "company"), "plc"),
    (("private", "limited", "company"), "ltd"),
    (("sole", "proprietorship"), "sole_prop"),
    (("proprietary", "limited"), "pty_ltd"),
    (("gesellschaft", "mit", "beschrankter", "haftung"), "gmbh"),
    (("gesellschaft", "mit", "beschraenkter", "haftung"), "gmbh"),
    (("societe", "anonyme"), "sa"),
    (("sociedad", "anonima"), "sa"),
    (("societe", "par", "actions", "simplifiee"), "sas"),
    (("societe", "a", "responsabilite", "limitee"), "sarl"),
    (("gmbh", "and", "co", "kg"), "gmbh_co_kg"),
    (("s", "a", "de", "c", "v"), "sa_cv"),
    (("s", "a", "de", "cv"), "sa_cv"),
    (("sa", "de", "c", "v"), "sa_cv"),
    (("sa", "de", "cv"), "sa_cv"),
    (("pty", "ltd"), "pty_ltd"),
    (("pte", "ltd"), "pte_ltd"),
    (("sdn", "bhd"), "sdn_bhd"),
    (("co", "op"), "cooperative"),
    (("co", "operative"), "cooperative"),
)

_LEGAL_MULTI_FIRST = frozenset(phrase[0] for phrase, _form in _LEGAL_MULTI)

_LEGAL_SINGLE: dict[str, str] = {
    "cooperative": "cooperative",
    "coop": "cooperative",
    "inc": "inc",
    "incorporated": "inc",
    "corp": "corp",
    "corporation": "corp",
    "co": "co",
    "company": "co",
    "ltd": "ltd",
    "limited": "ltd",
    "llc": "llc",
    "lc": "lc",
    "llp": "llp",
    "lp": "lp",
    "pc": "pc",
    "pllc": "pllc",
    "pllp": "pllp",
    "pa": "pa",
    "plc": "plc",
    "sole_prop": "sole_prop",
    "gmbh": "gmbh",
    "aktiengesellschaft": "ag",
    "aksjeselskap": "as",
    "gmbh_co_kg": "gmbh_co_kg",
    "ag": "ag",
    "bv": "bv",
    "nv": "nv",
    "sa": "sa",
    "sa_cv": "sa_cv",
    "sas": "sas",
    "sarl": "sarl",
    "srl": "srl",
    "spa": "spa",
    "ltda": "ltda",
    "limitada": "ltda",
    "eireli": "eireli",
    "eurl": "eurl",
    "sasu": "sasu",
    "snc": "snc",
    "scp": "scp",
    "sci": "sci",
    "kg": "kg",
    "ohg": "ohg",
    "ug": "ug",
    "oy": "oy",
    "oyj": "oyj",
    "ab": "ab",
    "as": "as",
    "pty_ltd": "pty_ltd",
    "pte_ltd": "pte_ltd",
    "sdn_bhd": "sdn_bhd",
}

# Dotted or spaced initials such as L.L.C. and S.A.R.L. are compacted only at
# the end of a name.  Longest patterns are tested first.
_INITIAL_FORMS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("p", "l", "l", "c"), "pllc"),
    (("l", "l", "c"), "llc"),
    (("l", "l", "p"), "llp"),
    (("s", "a", "r", "l"), "sarl"),
    (("s", "a", "s"), "sas"),
    (("s", "r", "l"), "srl"),
    (("s", "p", "a"), "spa"),
    (("o", "y", "j"), "oyj"),
    (("l", "c"), "lc"),
    (("l", "p"), "lp"),
    (("p", "c"), "pc"),
    (("p", "a"), "pa"),
    (("s", "a"), "sa"),
    (("b", "v"), "bv"),
    (("n", "v"), "nv"),
    (("a", "g"), "ag"),
    (("k", "g"), "kg"),
    (("o", "y"), "oy"),
    (("a", "b"), "ab"),
    (("a", "s"), "as"),
)


@dataclass(frozen=True)
class _Name:
    cores: tuple[str, ...]
    forms: tuple[str, ...]

    @property
    def core(self) -> str:
        return self.cores[0] if self.cores else ""

    @property
    def form(self) -> str | None:
        return self.forms[0] if self.forms else None


def _strip_alias(tokens: list[str]) -> list[str]:
    """Drop a trailing d/b/a clause; keep the part that precedes it."""

    markers: tuple[tuple[str, ...], ...] = (
        ("doing", "business", "as"),
        ("formerly", "known", "as"),
        ("d", "b", "a"),
        ("dba",),
        ("aka",),
        ("fka",),
        ("formerly",),
    )
    for index in range(1, len(tokens)):
        for marker in markers:
            if tuple(tokens[index : index + len(marker)]) == marker:
                return tokens[:index]
    return tokens


def _compact_letter_runs(tokens: list[str]) -> list[str]:
    compacted: list[str] = []
    index = 0
    while index < len(tokens):
        if len(tokens[index]) == 1 and tokens[index].isalpha():
            end = index
            while end < len(tokens) and len(tokens[end]) == 1 and tokens[end].isalpha():
                end += 1
            if end - index >= 2:
                compacted.append("".join(tokens[index:end]))
                index = end
                continue
        compacted.append(tokens[index])
        index += 1
    return compacted


def _compact_initials(tokens: list[str]) -> list[str]:
    for pattern, form in _INITIAL_FORMS:
        length = len(pattern)
        if len(tokens) >= length and tuple(tokens[-length:]) == pattern:
            return [*tokens[:-length], form]
    return tokens


def _join_single_letter_tokens(tokens: list[str]) -> list[str]:
    """Rejoin a detached single-letter prefix such as "O Reilly"."""

    joined: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if (
            len(token) == 1
            and token.isalpha()
            and following is not None
            and following.isalpha()
            and following not in _LEGAL_SINGLE
            and following not in _NAME_CONJUNCTIONS
            and following != "and"
            and following not in _LEADING_ARTICLES
        ):
            joined.append(token + following)
            index += 2
            continue
        joined.append(token)
        index += 1
    return joined


def _is_saint_name_token(tokens: list[str], index: int) -> bool:
    """True when "st" abbreviates Saint rather than Street inside a name."""

    if index + 1 >= len(tokens):
        return False
    following = tokens[index + 1]
    if not following.isalpha():
        return False
    if following in _LEGAL_SINGLE or following in _LEGAL_MULTI_FIRST:
        return False
    if following in _STREET_TYPES or following in _DIRECTIONS:
        return False
    if index > 0 and tokens[index - 1].isdigit():
        return False
    return True


def _expand_saint_tokens(tokens: list[str]) -> list[str]:
    return [
        "saint" if token == "st" and _is_saint_name_token(tokens, index) else token
        for index, token in enumerate(tokens)
    ]


def _canonical_ordinal_tokens(tokens: list[str]) -> list[str]:
    return [_ORDINAL_WORDS.get(token, token) for token in tokens]


def _name_tokens(raw: str, *, umlaut_as_digraph: bool) -> list[str]:
    tokens = _fold(
        raw, ampersand_as_and=True, umlaut_as_digraph=umlaut_as_digraph
    ).split()
    if len(tokens) > 1 and tokens[0] in _LEADING_ARTICLES:
        if not (len(tokens) > 2 and tokens[1] in _ARTICLE_COMPOUNDS):
            tokens = tokens[1:]
    tokens = _strip_alias(tokens)
    if tokens and tokens[-1] in {"sarl", "sas", "sasu", "eurl"}:
        tokens = ["and" if word == "et" else word for word in tokens]
    tokens = ["brothers" if word == "bros" else word for word in tokens]
    tokens = _compact_letter_runs(tokens)
    tokens = _join_single_letter_tokens(tokens)
    tokens = _expand_saint_tokens(tokens)
    tokens = _canonical_ordinal_tokens(tokens)
    tokens = _compact_initials(tokens)
    return tokens


def _parse_name_tokens(tokens: list[str]) -> _Name:
    if not tokens:
        return _Name((), ())

    forms: list[str] = []
    while tokens:
        matched = False
        for phrase, form in _LEGAL_MULTI:
            length = len(phrase)
            if len(tokens) >= length and tuple(tokens[-length:]) == phrase:
                forms.append(form)
                tokens = tokens[:-length]
                matched = True
                break
        if matched:
            continue
        if tokens[-1] in _LEGAL_SINGLE:
            forms.append(_LEGAL_SINGLE[tokens[-1]])
            tokens = tokens[:-1]
            continue
        break
    core = " ".join(tokens)
    return _Name((core,) if core else (), tuple(forms))


def _parse_name(raw: str) -> _Name:
    primary = _parse_name_tokens(_name_tokens(raw, umlaut_as_digraph=False))
    variant = _parse_name_tokens(_name_tokens(raw, umlaut_as_digraph=True))
    cores = tuple(
        dict.fromkeys(core for core in (primary.core, variant.core) if core)
    )
    forms = tuple(dict.fromkeys((*primary.forms, *variant.forms)))
    return _Name(cores, forms)


def _name_relation(left: _Name, right: _Name) -> _NameRelation:
    if not left.cores or not right.cores:
        return "unknown"
    if not set(left.cores) & set(right.cores):
        if left.forms and right.forms:
            return "core_conflict"
        return "unknown"
    if set(left.forms) == set(right.forms):
        return "equal"
    if not left.forms or not right.forms:
        return "one_sided_form"
    if set(left.forms) & set(right.forms):
        return "form_overlap"
    return "form_conflict"


# ---------------------------------------------------------------------------
# Authoritative identifiers
# ---------------------------------------------------------------------------

_AUTHORITIES = frozenset(
    {"lei", "ein", "uei", "cert", "siren", "cnpj", "chicago_account", "orgnr", "usdot"}
)

# Alternative spellings of an authority key, compared after removing case and
# every non-alphanumeric character.  Only keys that unambiguously name one
# register are listed.
_AUTHORITY_ALIASES: dict[str, str] = {
    "fdiccert": "cert",
    "fdiccertificate": "cert",
    "fdiccertnumber": "cert",
    "orgnr": "orgnr",
    "orgno": "orgnr",
    "organisasjonsnummer": "orgnr",
    "usdot": "usdot",
    "usdotnumber": "usdot",
    "dotnumber": "usdot",
}

_ID_LABELS: dict[str, tuple[str, ...]] = {
    "orgnr": ("organisasjonsnummer", "org nr", "orgnr", "org no", "nr", "no", "number", "num"),
    "usdot": (
        "us dot number",
        "usdot number",
        "us dot",
        "usdot",
        "dot number",
        "dot",
        "no",
        "number",
        "num",
    ),
}


def _authority_of(key: str) -> str | None:
    """Return the authority a caller's identifier key names, if it names one."""

    plain = key.strip().casefold()
    if plain in _AUTHORITIES:
        return plain
    return _AUTHORITY_ALIASES.get(re.sub(r"[^a-z0-9]", "", plain))


@dataclass(frozen=True)
class _Identifiers:
    values: dict[str, str]
    ambiguous: frozenset[str]


def _numeric(value: str, *, exact: int | None, minimum: int, maximum: int) -> str | None:
    if re.search(r"[A-Za-z]", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if exact is not None and len(digits) != exact:
        return None
    if not (minimum <= len(digits) <= maximum):
        return None
    return digits or None


def _lei_checksum_ok(value: str) -> bool:
    expanded: list[str] = []
    for character in value:
        if character.isdigit():
            expanded.append(character)
        else:
            expanded.append(str(ord(character) - 55))
    remainder = 0
    for digit in "".join(expanded):
        remainder = (remainder * 10 + int(digit)) % 97
    return remainder == 1


def _normalize_lei(value: str) -> str | None:
    compact = re.sub(r"[\s-]", "", value).upper()
    if not re.fullmatch(r"[A-Z0-9]{20}", compact):
        return None
    if not _lei_checksum_ok(compact):
        return None
    return compact


def _normalize_uei(value: str) -> str | None:
    compact = re.sub(r"[\s-]", "", value).upper()
    # SAM UEIs exclude I and O to avoid transcription errors.
    if not re.fullmatch(r"[A-HJ-NP-Z0-9]{12}", compact):
        return None
    if set(compact) == {"0"}:
        return None
    return compact


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, character in enumerate(reversed(digits)):
        number = int(character)
        if index % 2 == 1:
            number *= 2
            if number > 9:
                number -= 9
        total += number
    return total % 10 == 0


def _normalize_siren(value: str) -> str | None:
    digits = _numeric(value, exact=9, minimum=9, maximum=9)
    if digits is None or set(digits) == {"0"} or not _luhn_ok(digits):
        return None
    return digits


def _orgnr_checksum_ok(digits: str) -> bool:
    """Modulus-11 check of a Norwegian organisation number (weights 3,2,7,6,5,4,3,2)."""

    weights = (3, 2, 7, 6, 5, 4, 3, 2)
    total = sum(int(d) * w for d, w in zip(digits[:8], weights, strict=True))
    check = 11 - total % 11
    if check == 11:
        check = 0
    return check != 10 and digits[8] == str(check)


def _normalize_orgnr(value: str) -> str | None:
    digits = _numeric(_strip_labels(value, _ID_LABELS["orgnr"]), exact=9, minimum=9, maximum=9)
    if digits is None or set(digits) == {"0"} or not _orgnr_checksum_ok(digits):
        return None
    return digits


def _normalize_usdot(value: str) -> str | None:
    digits = _numeric(_strip_labels(value, _ID_LABELS["usdot"]), exact=None, minimum=1, maximum=8)
    return None if digits is None else (digits.lstrip("0") or None)


def _cnpj_checksum_ok(digits: str) -> bool:
    if set(digits) == {digits[0]}:
        return False
    first_weights = (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    second_weights = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    first_sum = sum(
        int(digit) * weight for digit, weight in zip(digits[:12], first_weights, strict=True)
    )
    first_remainder = first_sum % 11
    first_check = 0 if first_remainder < 2 else 11 - first_remainder
    second_sum = sum(
        int(digit) * weight for digit, weight in zip(digits[:13], second_weights, strict=True)
    )
    second_remainder = second_sum % 11
    second_check = 0 if second_remainder < 2 else 11 - second_remainder
    return digits[12] == str(first_check) and digits[13] == str(second_check)


def normalize_cnpj(value: str) -> str | None:
    digits = _numeric(value, exact=14, minimum=14, maximum=14)
    if digits is None or not _cnpj_checksum_ok(digits):
        return None
    return digits


def _strip_labels(value: str, labels: tuple[str, ...]) -> str:
    text = value.strip()
    changed = True
    while changed:
        changed = False
        for label in labels:
            match = re.match(
                rf"^{re.escape(label)}(?:\s*[:#.\-]\s*|\s+)",
                text,
                flags=re.IGNORECASE,
            )
            if match is not None and match.end() < len(text):
                text = text[match.end() :].strip()
                changed = True
                break
    return text


def _normalize_identifier(authority: str, value: str) -> str | None:
    if authority == "lei":
        return _normalize_lei(
            _strip_labels(value, ("legal entity identifier", "lei", "no", "number", "num"))
        )
    if authority == "uei":
        return _normalize_uei(
            _strip_labels(
                value, ("unique entity identifier", "uei", "no", "number", "num")
            )
        )
    if authority == "ein":
        digits = _numeric(
            _strip_labels(
                value, ("employer identification number", "ein", "no", "number", "num")
            ),
            exact=9,
            minimum=9,
            maximum=9,
        )
        if digits is None or set(digits) == {"0"}:
            return None
        return digits
    if authority == "siren":
        return _normalize_siren(
            _strip_labels(value, ("siren", "no", "number", "num"))
        )
    if authority == "orgnr":
        return _normalize_orgnr(value)
    if authority == "usdot":
        return _normalize_usdot(value)
    if authority == "cnpj":
        return normalize_cnpj(_strip_labels(value, ("cnpj", "no", "number", "num")))
    if authority == "cert":
        digits = _numeric(
            _strip_labels(
                value,
                (
                    "fdic certificate",
                    "fdic",
                    "certificate",
                    "cert",
                    "no",
                    "number",
                    "num",
                ),
            ),
            exact=None,
            minimum=1,
            maximum=8,
        )
        return None if digits is None else (digits.lstrip("0") or None)
    if authority == "chicago_account":
        digits = _numeric(
            _strip_labels(
                value, ("chicago account", "account", "acct", "no", "number", "num")
            ),
            exact=None,
            minimum=1,
            maximum=12,
        )
        return None if digits is None else (digits.lstrip("0") or None)
    return None


def _parse_identifiers(raw: dict[str, str]) -> _Identifiers:
    buckets: dict[str, set[str]] = {authority: set() for authority in _AUTHORITIES}
    for key, value in raw.items():
        authority = _authority_of(key)
        if authority is None:
            continue
        normalized = _normalize_identifier(authority, value)
        if normalized is not None:
            buckets[authority].add(normalized)

    values: dict[str, str] = {}
    ambiguous: set[str] = set()
    for authority, bucket in buckets.items():
        if len(bucket) == 1:
            values[authority] = next(iter(bucket))
        elif len(bucket) > 1:
            ambiguous.add(authority)
    return _Identifiers(values=values, ambiguous=frozenset(ambiguous))


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------

_STREET_TYPES: dict[str, str] = {
    "st": "street",
    "street": "street",
    "ave": "avenue",
    "av": "avenue",
    "avenue": "avenue",
    "blvd": "boulevard",
    "boulevard": "boulevard",
    "rd": "road",
    "road": "road",
    "dr": "drive",
    "drive": "drive",
    "ln": "lane",
    "lane": "lane",
    "ct": "court",
    "court": "court",
    "pl": "place",
    "place": "place",
    "pkwy": "parkway",
    "parkway": "parkway",
    "hwy": "highway",
    "highway": "highway",
    "cir": "circle",
    "circle": "circle",
    "ter": "terrace",
    "terrace": "terrace",
    "trl": "trail",
    "trail": "trail",
    "sq": "square",
    "square": "square",
    "expy": "expressway",
    "expressway": "expressway",
    "fwy": "freeway",
    "freeway": "freeway",
    "tpke": "turnpike",
    "turnpike": "turnpike",
    "rte": "route",
    "route": "route",
    "plz": "plaza",
    "plaza": "plaza",
    "aly": "alley",
    "alley": "alley",
    "way": "way",
    "loop": "loop",
    "bnd": "bend",
    "bend": "bend",
    "brg": "bridge",
    "bridge": "bridge",
    "walk": "walk",
    "row": "row",
    "avenida": "avenue",
    "alameda": "avenue",
    "rua": "street",
    "rue": "street",
    "chemin": "road",
    "travessa": "street",
    "rodovia": "highway",
    "estrada": "road",
    "praca": "plaza",
}

_DIRECTIONS: dict[str, str] = {
    "n": "north",
    "north": "north",
    "s": "south",
    "south": "south",
    "e": "east",
    "east": "east",
    "w": "west",
    "west": "west",
    "ne": "northeast",
    "northeast": "northeast",
    "nw": "northwest",
    "northwest": "northwest",
    "se": "southeast",
    "southeast": "southeast",
    "sw": "southwest",
    "southwest": "southwest",
}

_UNIT_MARKERS: dict[str, str] = {
    "apt": "apt",
    "apartment": "apt",
    "ste": "ste",
    "suite": "ste",
    "unit": "unit",
    "rm": "rm",
    "room": "rm",
    "fl": "fl",
    "floor": "fl",
    "bldg": "bldg",
    "building": "bldg",
    "dept": "dept",
    "lot": "lot",
}

_DIRECTION_CODES = frozenset({"n", "s", "e", "w", "ne", "nw", "se", "sw"})
_STREET_TYPE_WORDS = frozenset(_STREET_TYPES.values())
_PLACE_ABBREVIATIONS: dict[str, str] = {"mt": "mount", "ft": "fort"}
_BLOCK_MARKERS = frozenset({"quadra", "lote", "bloco", "setor", "km", "lot", "block", "sector"})

_HOUSE_NUMBER_WORDS: dict[str, str] = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
    "twenty": "20",
}


@dataclass(frozen=True)
class _Address:
    street: str
    unit: str | None
    city: str | None
    region: str | None
    postal: str | None
    country: str | None
    has_full: bool


def _is_po_box(tokens: list[str]) -> bool:
    return (
        tokens[:2] == ["po", "box"]
        or tokens[:3] == ["p", "o", "box"]
        or tokens[:3] == ["post", "office", "box"]
    )


def _street_ordinal(token: str) -> str | None:
    """Return the number of a street ordinal such as "3rd" or "third"."""

    written = _ORDINAL_WORDS.get(token, token)
    match = re.fullmatch(r"(\d{1,3})(?:st|nd|rd|th)", written)
    return match.group(1) if match else None


def _canonical_street_tokens(tokens: list[str]) -> list[str]:
    canonical: list[str] = []
    for index, token in enumerate(tokens):
        if index > 0 and _street_ordinal(token) is not None:
            canonical.append(str(_street_ordinal(token)))
        elif index == 0 and token in _HOUSE_NUMBER_WORDS:
            canonical.append(_HOUSE_NUMBER_WORDS[token])
        elif token == "st" and _is_saint_street_token(tokens, index):
            canonical.append("saint")
        elif token in _PLACE_ABBREVIATIONS:
            canonical.append(_PLACE_ABBREVIATIONS[token])
        elif token in _DIRECTIONS:
            canonical.append(_DIRECTIONS[token])
        elif token in _STREET_TYPES:
            canonical.append(_STREET_TYPES[token])
        else:
            canonical.append(token)
    return canonical


def _is_saint_street_token(tokens: list[str], index: int) -> bool:
    if index + 1 >= len(tokens):
        return False
    following = tokens[index + 1]
    if following in _STREET_TYPES or following in _DIRECTIONS:
        return False
    if index == 1:
        return True
    return index >= 2 and tokens[index - 1] in _DIRECTIONS


def _canonical_city_tokens(tokens: list[str]) -> list[str]:
    canonical: list[str] = []
    for index, token in enumerate(tokens):
        if token == "st" and (index == 0 or tokens[index - 1] in _DIRECTIONS):
            canonical.append("saint")
        elif token in _PLACE_ABBREVIATIONS:
            canonical.append(_PLACE_ABBREVIATIONS[token])
        elif token in _DIRECTIONS:
            canonical.append(_DIRECTIONS[token])
        else:
            canonical.append(token)
    return canonical


def _canonical_unit_tokens(tokens: list[str]) -> list[str]:
    canonical: list[str] = []
    for index, token in enumerate(tokens):
        if index == 0 and token in _UNIT_MARKERS:
            canonical.append("unit")
        elif index > 0 and token in {"no", "num", "number"}:
            continue
        else:
            canonical.append(token)
    return canonical


def _split_unit(tokens: list[str]) -> tuple[list[str], str | None]:
    for index, token in enumerate(tokens):
        if token not in _UNIT_MARKERS or index == 0:
            continue
        base = tokens[:index]
        unit = tokens[index:]
        if len(base) < 2 or len(unit) < 2:
            continue
        if unit[1] in _STREET_TYPES or unit[1] in _DIRECTIONS:
            continue
        return base, " ".join(_canonical_unit_tokens(unit))
    return tokens, None


def _last_street_type(tokens: list[str]) -> int | None:
    found: int | None = None
    for index, token in enumerate(tokens):
        if token in _STREET_TYPE_WORDS:
            found = index
    return found


def _looks_like_city(tokens: list[str]) -> bool:
    if not tokens:
        return False
    first = tokens[0]
    if any(character.isdigit() for character in first):
        return False
    if first in _UNIT_MARKERS:
        return False
    if _is_po_box(tokens):
        return False
    if tokens[-1] in _STREET_TYPES or tokens[-1] in _STREET_TYPE_WORDS:
        return False
    return True


def _prepare_address(raw: str) -> str:
    prepared = unicodedata.normalize("NFKC", raw)
    prepared = prepared.replace("#", " unit ")
    prepared = re.sub(r"\b(\d{5})-(\d{4})\b", r"\1\2", prepared)
    return re.sub(r"\b(\d{5})-(\d{3})\b", r"\1\2", prepared)


def _remove_tail(parts: list[list[str]], amount: int) -> list[list[str]]:
    remainder = parts[-1][:-amount]
    result = parts[:-1]
    if remainder:
        result.append(remainder)
    return result


def _pop_country(parts: list[list[str]]) -> tuple[str | None, list[list[str]]]:
    if not parts:
        return None, parts
    last = parts[-1]
    for phrase, code in _COUNTRY_PHRASES:
        length = len(phrase)
        if len(last) >= length and tuple(last[-length:]) == phrase:
            return code, _remove_tail(parts, length)
    return None, parts


def _has_house_number(tokens: list[str]) -> bool:
    if not tokens:
        return False
    first = _HOUSE_NUMBER_WORDS.get(tokens[0], tokens[0])
    if any(character.isdigit() for character in first):
        return True
    for index in range(min(3, len(tokens) - 1)):
        if tokens[index] in _BLOCK_MARKERS and any(
            character.isdigit() for character in tokens[index + 1]
        ):
            return True
    return False


def _starts_with_number(tokens: list[str]) -> bool:
    return _has_house_number(tokens)


def _reorder_house_number(tokens: list[str]) -> list[str]:
    """Move a trailing house number to the front for street-name-first formats."""

    if _has_house_number(tokens) or _is_po_box(tokens):
        return tokens
    for index in range(1, len(tokens)):
        token = tokens[index]
        if not token.isdigit() or len(token) > 5:
            continue
        if tokens[index - 1] in {"road", "highway", "route", "interstate"}:
            continue
        return [token, *tokens[:index], *tokens[index + 1 :]]
    return tokens


def _reorder_numeric_street_part(parts: list[list[str]]) -> list[list[str]]:
    """Handle the common international "street, number, city" ordering."""

    if not parts or _starts_with_number(parts[0]):
        return parts
    for index, part in enumerate(parts):
        if index > 0 and len(part) == 1 and part[0].isdigit():
            return [part, *parts[:index], *parts[index + 1 :]]
    return parts


def _is_postal(token: str) -> bool:
    if token.isdigit() and len(token) in {5, 8, 9}:
        return True
    return bool(re.fullmatch(r"[a-z]\d[a-z]\d[a-z]\d", token))


def _pop_postal(parts: list[list[str]]) -> tuple[str | None, list[list[str]]]:
    if not parts:
        return None, parts
    last = parts[-1]
    if len(last) >= 2:
        left, right = last[-2], last[-1]
        if re.fullmatch(r"[a-z]\d[a-z]", left) and re.fullmatch(r"\d[a-z]\d", right):
            return (left + right).upper(), _remove_tail(parts, 2)
    if last and _is_postal(last[-1]):
        token = last[-1]
        return (token.upper() if not token.isdigit() else token), _remove_tail(parts, 1)
    return None, parts


def _pop_region(
    parts: list[list[str]], country: str | None
) -> tuple[str | None, list[list[str]]]:
    if not parts:
        return None, parts
    last = parts[-1]
    if not last:
        return None, parts

    # A single no-comma address ending in a directional abbreviation is not a
    # state code.  "123 Main St NE" is a street direction, not Nebraska.
    if (
        len(parts) == 1
        and len(last) >= 2
        and last[-1] in _DIRECTION_CODES
        and last[-2] in _STREET_TYPES
    ):
        return None, parts

    if country == "br":
        region = _match_region(last, _BR_STATE_PHRASES, _BR_STATE_CODES, "state_br")
        return _consume_region(parts, last, region, _BR_STATE_CODES, _BR_STATE_PHRASES)

    if country == "ca":
        region = _match_region(last, _CA_PROVINCE_PHRASES, _CA_PROVINCE_CODES, "province")
        return _consume_region(parts, last, region, _CA_PROVINCE_CODES, _CA_PROVINCE_PHRASES)

    if country == "fr":
        return None, parts

    region = _match_region(last, _US_STATE_PHRASES, _US_STATE_CODES, "state")
    if region is not None:
        return _consume_region(parts, last, region, _US_STATE_CODES, _US_STATE_PHRASES)
    if country is None:
        region = _match_region(last, _CA_PROVINCE_PHRASES, _CA_PROVINCE_CODES, "province")
        if region is not None:
            return _consume_region(
                parts, last, region, _CA_PROVINCE_CODES, _CA_PROVINCE_PHRASES
            )
        if last[-1] in _BR_UNIQUE_CODES:
            return f"state_br:{last[-1]}", _remove_tail(parts, 1)
    return None, parts


def _match_region(
    tokens: list[str],
    phrases: tuple[tuple[tuple[str, ...], str], ...],
    codes: frozenset[str],
    namespace: str,
) -> str | None:
    for phrase, code in phrases:
        length = len(phrase)
        if len(tokens) >= length and tuple(tokens[-length:]) == phrase:
            return f"{namespace}:{code}"
    if tokens and tokens[-1] in codes:
        return f"{namespace}:{tokens[-1]}"
    return None


def _consume_region(
    parts: list[list[str]],
    last: list[str],
    region: str | None,
    codes: frozenset[str],
    phrases: tuple[tuple[tuple[str, ...], str], ...],
) -> tuple[str | None, list[list[str]]]:
    if region is None:
        return None, parts
    if last and last[-1] in codes:
        return region, _remove_tail(parts, 1)
    for phrase, _code in phrases:
        length = len(phrase)
        if len(last) >= length and tuple(last[-length:]) == phrase:
            return region, _remove_tail(parts, length)
    return region, parts


def _parse_address(raw: str | None) -> _Address | None:
    if raw is None or not raw.strip():
        return None
    prepared = _prepare_address(raw)
    raw_parts = [part.strip() for part in prepared.split(",") if part.strip()]
    parts = [_fold(part, ampersand_as_and=False).split() for part in raw_parts]
    parts = [part for part in parts if part]
    if not parts:
        return None

    country, parts = _pop_country(parts)
    postal, parts = _pop_postal(parts)
    if postal is None and len(parts) >= 2 and len(parts[-1]) >= 2:
        last = parts[-1]
        remainder = last[1:]
        if _is_postal(last[0]) and _looks_like_city(remainder):
            postal = last[0].upper() if not last[0].isdigit() else last[0]
            parts[-1] = remainder
    region, parts = _pop_region(parts, country)

    city: str | None = None
    unit: str | None = None

    if len(parts) >= 2:
        candidate = parts[-1]
        if _looks_like_city(candidate):
            city = " ".join(_canonical_city_tokens(candidate))
            street_parts = parts[:-1]
        else:
            street_parts = parts
        street_parts = _reorder_numeric_street_part(street_parts)
        street_tokens = " ".join(" ".join(part) for part in street_parts).split()
        street_tokens, unit = _split_unit(street_tokens)
        street_tokens = _reorder_house_number(street_tokens)
        street_tokens = _canonical_street_tokens(street_tokens)
        street = " ".join(street_tokens)
    elif len(parts) == 1:
        tokens, unit = _split_unit(parts[0])
        tokens = _reorder_house_number(tokens)
        tokens = _canonical_street_tokens(tokens)
        suffix = _last_street_type(tokens)
        if suffix is not None:
            city_start = suffix + 1
            while city_start < len(tokens) and tokens[city_start] in _DIRECTIONS.values():
                city_start += 1
            while (
                city_start < len(tokens)
                and tokens[city_start].isdigit()
                and tokens[suffix] in {"road", "highway", "route"}
            ):
                city_start += 1
            if city_start < len(tokens):
                street = " ".join(tokens[:city_start])
                city = " ".join(_canonical_city_tokens(tokens[city_start:]))
            else:
                street = " ".join(tokens)
        else:
            street = " ".join(tokens)
    else:
        street = ""

    street_tokens = street.split()
    has_number = _has_house_number(street_tokens)
    has_street_name = len(street_tokens) >= 2
    has_locality = bool(city or region or postal)
    has_full = (
        has_number
        and has_street_name
        and has_locality
        and not _is_po_box(street_tokens)
    )
    if country is not None and region is not None and _region_country(region) != country:
        has_full = False
    return _Address(
        street=street,
        unit=unit,
        city=city,
        region=region,
        postal=postal,
        country=country,
        has_full=has_full,
    )


def _with_jurisdiction_locality(
    address: _Address | None, jurisdiction: _Jurisdiction, other: _Address | None
) -> _Address | None:
    """Use a record's jurisdiction when its street line omits the locality."""

    if address is None or address.has_full:
        return address
    if not address.street or address.city or address.region or address.postal:
        return address
    street_tokens = address.street.split()
    if len(street_tokens) < 2 or _is_po_box(street_tokens) or not _has_house_number(street_tokens):
        return address
    city: str | None = None
    region: str | None = None
    if other is not None and other.city:
        if not _contains_phrase(jurisdiction.text.split(), tuple(other.city.split())):
            return address
        city = other.city
        if other.region and other.region in jurisdiction.keys:
            region = other.region
    elif other is not None and other.region and other.region in jurisdiction.keys:
        region = other.region
    if city is None and region is None:
        return address
    return replace(address, city=city, region=region, has_full=True)


def _postal_compatible(left: str, right: str) -> bool:
    if left == right:
        return True
    if left.isdigit() and right.isdigit() and len(left) >= 5 and len(right) >= 5:
        if len(left) == len(right):
            return False
        return left[:5] == right[:5]
    return False


def _address_relation(left: _Address | None, right: _Address | None) -> _AddressRelation:
    if left is None or right is None or not left.has_full or not right.has_full:
        return "insufficient"
    if left.street != right.street:
        return "mismatch"
    if left.unit and right.unit and left.unit != right.unit:
        return "mismatch"
    if left.city and right.city and left.city != right.city:
        return "mismatch"
    if left.region and right.region and left.region != right.region:
        return "mismatch"
    if left.country and right.country and left.country != right.country:
        return "mismatch"
    if left.postal and right.postal and not _postal_compatible(left.postal, right.postal):
        return "mismatch"
    common_locality = (
        (left.city is not None and right.city is not None)
        or (left.region is not None and right.region is not None)
        or (left.postal is not None and right.postal is not None)
    )
    return "match" if common_locality else "insufficient"


# ---------------------------------------------------------------------------
# Regions and jurisdictions
# ---------------------------------------------------------------------------

_US_STATE_NAMES: dict[str, str] = {
    "alabama": "al",
    "alaska": "ak",
    "arizona": "az",
    "arkansas": "ar",
    "california": "ca",
    "colorado": "co",
    "connecticut": "ct",
    "delaware": "de",
    "district of columbia": "dc",
    "florida": "fl",
    "georgia": "ga",
    "hawaii": "hi",
    "idaho": "id",
    "illinois": "il",
    "indiana": "in",
    "iowa": "ia",
    "kansas": "ks",
    "kentucky": "ky",
    "louisiana": "la",
    "maine": "me",
    "maryland": "md",
    "massachusetts": "ma",
    "michigan": "mi",
    "minnesota": "mn",
    "mississippi": "ms",
    "missouri": "mo",
    "montana": "mt",
    "nebraska": "ne",
    "nevada": "nv",
    "new hampshire": "nh",
    "new jersey": "nj",
    "new mexico": "nm",
    "new york": "ny",
    "north carolina": "nc",
    "north dakota": "nd",
    "ohio": "oh",
    "oklahoma": "ok",
    "oregon": "or",
    "pennsylvania": "pa",
    "puerto rico": "pr",
    "rhode island": "ri",
    "south carolina": "sc",
    "south dakota": "sd",
    "tennessee": "tn",
    "texas": "tx",
    "utah": "ut",
    "vermont": "vt",
    "virginia": "va",
    "washington": "wa",
    "west virginia": "wv",
    "wisconsin": "wi",
    "wyoming": "wy",
}

_US_STATE_CODES = frozenset(_US_STATE_NAMES.values())
_US_STATE_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        ((tuple(name.split()), code) for name, code in _US_STATE_NAMES.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

_CA_PROVINCE_NAMES: dict[str, str] = {
    "alberta": "ab",
    "british columbia": "bc",
    "manitoba": "mb",
    "new brunswick": "nb",
    "newfoundland and labrador": "nl",
    "nova scotia": "ns",
    "northwest territories": "nt",
    "nunavut": "nu",
    "ontario": "on",
    "prince edward island": "pe",
    "quebec": "qc",
    "saskatchewan": "sk",
    "yukon": "yt",
}

_CA_PROVINCE_CODES = frozenset(_CA_PROVINCE_NAMES.values())
_CA_PROVINCE_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        ((tuple(name.split()), code) for name, code in _CA_PROVINCE_NAMES.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

_BR_STATE_NAMES: dict[str, str] = {
    "acre": "ac",
    "alagoas": "al",
    "amapa": "ap",
    "amazonas": "am",
    "bahia": "ba",
    "ceara": "ce",
    "distrito federal": "df",
    "espirito santo": "es",
    "goias": "go",
    "maranhao": "ma",
    "mato grosso": "mt",
    "mato grosso do sul": "ms",
    "minas gerais": "mg",
    "para": "pa",
    "paraiba": "pb",
    "parana": "pr",
    "pernambuco": "pe",
    "piaui": "pi",
    "rio de janeiro": "rj",
    "rio grande do norte": "rn",
    "rio grande do sul": "rs",
    "rondonia": "ro",
    "roraima": "rr",
    "santa catarina": "sc",
    "sao paulo": "sp",
    "sergipe": "se",
    "tocantins": "to",
}

_BR_STATE_CODES = frozenset(_BR_STATE_NAMES.values())
_BR_UNIQUE_CODES = _BR_STATE_CODES - _US_STATE_CODES - _CA_PROVINCE_CODES
_BR_STATE_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        ((tuple(name.split()), code) for name, code in _BR_STATE_NAMES.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

_COUNTRY_NAMES: dict[str, str] = {
    "united states": "us",
    "united states of america": "us",
    "u s": "us",
    "u s a": "us",
    "usa": "us",
    "us": "us",
    "canada": "ca",
    "united kingdom": "gb",
    "great britain": "gb",
    "uk": "gb",
    "france": "fr",
    "brazil": "br",
    "brasil": "br",
    "mexico": "mx",
    "germany": "de",
    "deutschland": "de",
    "spain": "es",
    "espana": "es",
    "italy": "it",
    "italia": "it",
    "portugal": "pt",
    "netherlands": "nl",
    "belgium": "be",
    "switzerland": "ch",
    "ireland": "ie",
    "australia": "au",
    "new zealand": "nz",
    "china": "cn",
    "japan": "jp",
    "south africa": "za",
    "india": "in",
    "indonesia": "id",
    "colombia": "co",
    "malta": "mt",
    "norway": "no",
    "norge": "no",
}

_COUNTRY_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        ((tuple(name.split()), code) for name, code in _COUNTRY_NAMES.items()),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

# Two-letter codes that do not collide with a US state abbreviation.  When a
# code collides, the state reading wins; a country must be written in full.
_JURISDICTION_COUNTRY_CODES: frozenset[str] = frozenset(
    {
        "us",
        "usa",
        "uk",
        "gb",
        "br",
        "fr",
        "mx",
        "cn",
        "jp",
        "au",
        "nz",
        "ch",
        "nl",
        "be",
        "ie",
        "es",
        "it",
        "pt",
        "za",
    }
)


# Every written name of a place with its key, the longest name first.
_PLACE_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        (
            (("washington", "dc"), "state:dc"),
            (("washington", "d", "c"), "state:dc"),
            *((phrase, f"country:{code}") for phrase, code in _COUNTRY_PHRASES),
            *((phrase, f"state_br:{code}") for phrase, code in _BR_STATE_PHRASES),
            *((phrase, f"state:{code}") for phrase, code in _US_STATE_PHRASES),
            *((phrase, f"province:{code}") for phrase, code in _CA_PROVINCE_PHRASES),
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


@dataclass(frozen=True)
class _Jurisdiction:
    keys: frozenset[str]
    text: str


def _contains_phrase(tokens: list[str], phrase: tuple[str, ...]) -> bool:
    length = len(phrase)
    return any(tuple(tokens[index : index + length]) == phrase for index in range(len(tokens)))


def _parse_jurisdiction(raw: str | None) -> _Jurisdiction:
    if raw is None or not raw.strip():
        return _Jurisdiction(frozenset(), "")
    text = _fold(raw, ampersand_as_and=False)
    tokens = text.split()
    keys: set[str] = set()

    # The longest name of a place wins, so West Virginia is not also Virginia.
    free = list(tokens)
    for phrase, key in _PLACE_PHRASES:
        length = len(phrase)
        for index in range(len(free) - length + 1):
            if tuple(free[index : index + length]) == phrase:
                keys.add(key)
                free[index : index + length] = [""] * length

    for token in tokens:
        if token in _JURISDICTION_COUNTRY_CODES:
            keys.add(f"country:{token}")

    brazil_context = "country:br" in keys

    for token in tokens:
        if token in _BR_STATE_CODES and (brazil_context or token in _BR_UNIQUE_CODES):
            keys.add(f"state_br:{token}")

    for token in tokens:
        if token in _US_STATE_CODES:
            if brazil_context and token in _BR_STATE_CODES:
                keys.add(f"state_br:{token}")
            else:
                keys.add(f"state:{token}")

    for token in tokens:
        if token in _CA_PROVINCE_CODES:
            if brazil_context and token in _BR_STATE_CODES:
                keys.add(f"state_br:{token}")
            else:
                keys.add(f"province:{token}")

    return _Jurisdiction(keys=frozenset(keys), text=text)


def _is_region_key(key: str) -> bool:
    return key.startswith(("state:", "state_br:", "province:"))


def _region_country(key: str) -> str | None:
    if key.startswith("state:"):
        return "us"
    if key.startswith("province:"):
        return "ca"
    if key.startswith("state_br:"):
        return "br"
    if key.startswith("country:"):
        return key.partition(":")[2]
    return None


def _jurisdictions_compatible(left: _Jurisdiction, right: _Jurisdiction) -> bool:
    if not left.text or not right.text:
        return True
    if not left.keys or not right.keys:
        return left.text == right.text

    left_regions = {key for key in left.keys if _is_region_key(key)}
    right_regions = {key for key in right.keys if _is_region_key(key)}
    left_countries = {key for key in left.keys if key.startswith("country:")}
    right_countries = {key for key in right.keys if key.startswith("country:")}

    if left_regions and right_regions:
        return bool(left_regions & right_regions)
    if left_regions and right_countries:
        return bool({_region_country(key) for key in left_regions} & {
            _region_country(key) for key in right_countries
        })
    if left_countries and right_regions:
        return bool({_region_country(key) for key in left_countries} & {
            _region_country(key) for key in right_regions
        })
    if left_countries and right_countries:
        return bool(left_countries & right_countries)
    return left.text == right.text


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Profile:
    name: _Name
    address: _Address | None
    jurisdiction: _Jurisdiction
    identifiers: dict[str, str]
    ambiguous: frozenset[str]


def _profile(entity: EntityInput) -> _Profile:
    identifiers = _parse_identifiers(entity.identifiers)
    return _Profile(
        name=_parse_name(entity.name),
        address=_parse_address(entity.address),
        jurisdiction=_parse_jurisdiction(entity.jurisdiction),
        identifiers=identifiers.values,
        ambiguous=identifiers.ambiguous,
    )


def _match(reason: str) -> Resolution:
    return Resolution(status="match", reason=reason)


def _different(reason: str) -> Resolution:
    return Resolution(status="different", reason=reason)


def _unresolved(reason: str) -> Resolution:
    return Resolution(status="unresolved", reason=reason)


def _domestic_conflicts(
    left: EntityInput, right: EntityInput, countries: frozenset[str]
) -> list[str]:
    """Surface conflicting claims even when a checksum precludes authoritative comparison.

    A domestic registration is relevant when the supplied jurisdiction identifies
    that register or a record supplies a valid number under that authority. Invalid
    values are never positive evidence, even when both records repeat them.
    """
    if not left.identifiers or not right.identifiers:
        return []
    flags = []
    for authority, country, size in (("siren", "fr", 9), ("cnpj", "br", 14), ("orgnr", "no", 9)):
        claimed = [
            {
                digits
                for name, value in entity.identifiers.items()
                if _authority_of(name) == authority
                and (digits := _numeric(
                    _strip_labels(
                        value, _ID_LABELS.get(authority, (authority, "no", "number", "num"))
                    ),
                    exact=size, minimum=size, maximum=size,
                ))
                and set(digits) != {"0"}
            }
            for entity in (left, right)
        ]
        if not all(claimed) or claimed[0] == claimed[1]:
            continue
        values = claimed[0] | claimed[1]
        valid = {_normalize_identifier(authority, v) for v in values}
        if None in valid and (f"country:{country}" in countries or len(valid) > 1):
            flags.append(authority)
    return flags


def compare(left: EntityInput, right: EntityInput) -> Resolution:
    """Compare two operator records using only explicit, reproducible evidence."""

    left_profile = _profile(left)
    right_profile = _profile(right)

    ambiguous = sorted(left_profile.ambiguous | right_profile.ambiguous)
    if ambiguous:
        return _unresolved(
            "ambiguous normalized identifier values within one record: " + ", ".join(ambiguous)
        )

    common = sorted(set(left_profile.identifiers) & set(right_profile.identifiers))
    conflicts = [
        authority
        for authority in common
        if left_profile.identifiers[authority] != right_profile.identifiers[authority]
    ]
    if conflicts:
        return _different("conflicting authoritative identifiers: " + ", ".join(conflicts))

    countries = left_profile.jurisdiction.keys | right_profile.jurisdiction.keys
    if flagged := _domestic_conflicts(left, right, countries):
        return _unresolved(
            "conflicting registration claims with a failed checksum: " + ", ".join(flagged)
        )

    agreements = common
    relation = _name_relation(left_profile.name, right_profile.name)

    if agreements:
        authorities = ", ".join(agreements)
        if relation in {"equal", "one_sided_form", "form_overlap"}:
            return _match(
                f"authoritative identifier agreement ({authorities}) and a compatible "
                "normalized legal name"
            )
        if relation == "unknown" and (
            not left_profile.name.core or not right_profile.name.core
        ):
            return _match(
                f"authoritative identifier agreement ({authorities}) with no contradictory "
                "name evidence"
            )
        if relation == "form_conflict":
            return _unresolved(
                f"authoritative identifier agreement ({authorities}) is contradicted by "
                "different legal forms"
            )
        if relation == "core_conflict":
            return _unresolved(
                f"authoritative identifier agreement ({authorities}) is contradicted by "
                "different normalized legal names"
            )
        return _unresolved(
            f"authoritative identifier agreement ({authorities}) but the names do not "
            "establish a compatible legal identity"
        )

    if relation == "form_overlap":
        return _unresolved(
            "legal forms overlap but are not identical; a common authoritative identifier "
            "is required"
        )

    if relation == "form_conflict":
        forms = sorted(set(left_profile.name.forms) | set(right_profile.name.forms))
        return _different("materially different legal forms: " + " vs ".join(forms))

    if relation == "core_conflict":
        return _different(
            "different normalized legal names; both records assert a legal form"
        )

    if relation == "equal":
        left_address = _with_jurisdiction_locality(
            left_profile.address, left_profile.jurisdiction, right_profile.address
        )
        right_address = _with_jurisdiction_locality(
            right_profile.address, right_profile.jurisdiction, left_profile.address
        )
        address_relation = _address_relation(left_address, right_address)
        if address_relation == "insufficient":
            return _unresolved(
                "same normalized name but no corroborating full street address with a common "
                "locality or jurisdiction"
            )
        if address_relation == "mismatch":
            return _unresolved(
                "same normalized name but full street addresses differ; different "
                "establishments are not resolved on names alone"
            )
        if not _jurisdictions_compatible(
            left_profile.jurisdiction, right_profile.jurisdiction
        ):
            return _unresolved(
                "same normalized name and address but jurisdiction evidence conflicts"
            )
        basis = (
            "same normalized legal name"
            if left_profile.name.form is not None
            else "same normalized name with no legal form asserted"
        )
        return _match(
            basis + " and a corroborating full street address; no common authoritative identifier"
        )

    if relation == "one_sided_form":
        return _unresolved(
            "the legal core agrees but only one record asserts a legal form; a common "
            "authoritative identifier is required"
        )

    if not left_profile.name.core or not right_profile.name.core:
        return _unresolved(
            "a record has no usable name and there is no common authoritative identifier"
        )
    return _unresolved(
        "no common authoritative identifier and the names do not agree as legal names; "
        "trade-name differences are not proof of distinct operators"
    )
