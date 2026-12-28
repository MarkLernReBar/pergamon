"""Conservative association checks for records joined across public sources.

A shared name is a lead, not an identity, and geography can only be compared
through identifiers a publisher states on the record itself (a FEMA panel
number's state prefix, a NOAA event's state column). The money workflows use
these helpers to keep candidate rows honest: a link cites fields from both
records, gaps carry the reason, and nothing is confirmed without a shared
identifier.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Literal

from pergamon.questions import Link, Row
from pergamon.run import Pick

LinkStatus = Literal["match", "unresolved", "different"]

# FIPS 6-4 state codes. A FEMA NFHL panel identifier (DFIRM_ID) begins with
# the two-digit state FIPS code, and NOAA Storm Events rows carry the state
# name, so both sides of a point/storm association can cite a public geo id.
_FIPS_TO_USPS: dict[str, str] = {
    "01": "AL",
    "02": "AK",
    "04": "AZ",
    "05": "AR",
    "06": "CA",
    "08": "CO",
    "09": "CT",
    "10": "DE",
    "11": "DC",
    "12": "FL",
    "13": "GA",
    "15": "HI",
    "16": "ID",
    "17": "IL",
    "18": "IN",
    "19": "IA",
    "20": "KS",
    "21": "KY",
    "22": "LA",
    "23": "ME",
    "24": "MD",
    "25": "MA",
    "26": "MI",
    "27": "MN",
    "28": "MS",
    "29": "MO",
    "30": "MT",
    "31": "NE",
    "32": "NV",
    "33": "NH",
    "34": "NJ",
    "35": "NM",
    "36": "NY",
    "37": "NC",
    "38": "ND",
    "39": "OH",
    "40": "OK",
    "41": "OR",
    "42": "PA",
    "44": "RI",
    "45": "SC",
    "46": "SD",
    "47": "TN",
    "48": "TX",
    "49": "UT",
    "50": "VT",
    "51": "VA",
    "53": "WA",
    "54": "WV",
    "55": "WI",
    "56": "WY",
    "60": "AS",
    "66": "GU",
    "69": "MP",
    "72": "PR",
    "78": "VI",
}

_STATE_NAMES: dict[str, str] = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
    "AS": "American Samoa",
    "GU": "Guam",
    "MP": "Northern Mariana Islands",
    "PR": "Puerto Rico",
    "VI": "U.S. Virgin Islands",
}

_STATE_CODES = frozenset(_STATE_NAMES)


def _state_key(value: str) -> str:
    """Normalize a spelled-out state name the way NOAA prints it in CSV columns."""
    return " ".join(re.sub(r"[^A-Za-z ]+", " ", value).split()).upper()


_NAME_TO_CODE = {_state_key(name): code for code, name in _STATE_NAMES.items()}
_NAME_TO_CODE.update({"VIRGIN ISLANDS": "VI"})

# Legal-form words that do not distinguish one firm from another.
_LEGAL_SUFFIXES = frozenset(
    {
        "inc",
        "incorporated",
        "llc",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "co",
        "company",
        "lp",
        "llp",
        "lllp",
        "plc",
        "pc",
        "pa",
        "na",
        "dba",
        "fka",
        "aka",
    }
)

_PARENTHETICAL = re.compile(r"\(([^()]+)\)\s*$")


def _ending(tokens: list[str]) -> int:
    """How many words the legal form at the end takes. L.L.C. is read as three letters."""
    if tokens and tokens[-1] in _LEGAL_SUFFIXES:
        return 1
    for size in (4, 3, 2):
        letters = tokens[-size:]
        if (
            len(tokens) > size
            and all(len(letter) == 1 for letter in letters)
            and "".join(letters) in _LEGAL_SUFFIXES
        ):
            return size
    return 0


def canonical_tokens(name: str) -> tuple[str, ...]:
    """Tokenize an organization name, dropping punctuation and legal-form words.

    An accent does not make another word, so Peña is also Pena. Letters of every script count,
    because two names that differ only in such letters are two names.
    """
    plain = re.sub("[\u0300-\u036f]", "", unicodedata.normalize("NFD", name))
    text = unicodedata.normalize("NFC", plain).casefold()
    tokens = [token for token in re.split(r"[\W_]+", text.replace("&", " and ")) if token]
    while size := _ending(tokens):
        del tokens[-size:]
    return tuple(tokens)


def same_organization_name(left: str, right: str) -> bool:
    """Whether two names plausibly name the same organization.

    Conservative by design: equality of the normalized token sets after legal
    forms are dropped. A shared brand token alone, or a name contained inside
    a longer different name, is not a match.
    """
    a, b = canonical_tokens(left), canonical_tokens(right)
    if not a or not b:
        return False
    return sorted(a) == sorted(b)


def name_variants(title: str) -> tuple[str, ...]:
    """The organization names a record title stands for.

    TDLR license rows name a licensee and, in trailing parentheses, the firm
    they hold the license for. When a parenthetical firm is present it is the
    only organization name; the surrounding text is a person.
    """
    employer = _PARENTHETICAL.search(title.strip())
    if employer:
        return (employer.group(1).strip(),)
    return (title.strip(),)


def screening_aliases(alt_names: str) -> list[str]:
    """Split a Consolidated Screening List alt-names field into candidate names."""
    return [alias.strip() for alias in alt_names.split(";") if alias.strip()]


def state_from_dfirm(dfirm_id: str) -> str | None:
    """The USPS state code carried by a FEMA panel identifier's FIPS prefix."""
    match = re.match(r"^(\d{2})", dfirm_id.strip())
    return _FIPS_TO_USPS.get(match.group(1)) if match else None


def state_code_for_name(value: str) -> str | None:
    """Accept a USPS code or a publisher's spelled-out state name."""
    token = value.strip().upper()
    if len(token) == 2 and token in _STATE_CODES:
        return token
    return _NAME_TO_CODE.get(_state_key(value))


def state_name(code: str | None) -> str:
    """A readable state name for messages, falling back to the code itself."""
    if code is None:
        return "an unrecognized state"
    return _STATE_NAMES.get(code, code)


def distance_km(lat1: object, lon1: object, lat2: object, lon2: object) -> float | None:
    """Great-circle distance in kilometres, or None when either point is unusable."""

    def number(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            return float(value)
        except ValueError:
            return None

    start_lat, start_lon, end_lat, end_lon = (
        number(lat1),
        number(lon1),
        number(lat2),
        number(lon2),
    )
    if (
        start_lat is None
        or start_lon is None
        or end_lat is None
        or end_lon is None
        or not (
            -90 <= start_lat <= 90
            and -90 <= end_lat <= 90
            and -180 <= start_lon <= 180
            and -180 <= end_lon <= 180
        )
    ):
        return None
    lat1_r, lat2_r = math.radians(start_lat), math.radians(end_lat)
    d_lat = lat2_r - lat1_r
    d_lon = math.radians(end_lon - start_lon)
    h = math.sin(d_lat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(d_lon / 2) ** 2
    return round(2 * 6371.0088 * math.asin(math.sqrt(h)), 1)


def link_record(
    row: Row,
    other: Pick,
    relation: str,
    *,
    status: LinkStatus,
    reason: str,
    keys: tuple[str, ...] = ("identifiers",),
) -> None:
    """Merge another record's cited fields into a row and record the association.

    The link cites a field from each side so a reader can audit the decision;
    the status carries the verdict, and the reason carries the evidence. When
    neither side publishes a citable field the merge is skipped entirely
    rather than linked on nothing.
    """
    own = row.fields.get("id")
    if own is not None and own.source == other.source and own.record_id == other.record.id:
        return
    prefix = relation + "."
    row.fields.update({prefix + name: cell for name, cell in other.row().fields.items()})
    fields: list[str] = []
    for key in (*keys, "title", "id"):
        if key in row.fields and prefix + key in row.fields:
            fields = [key, prefix + key]
            break
    if not fields:
        return
    row.links[relation] = Link(status=status, reason=reason, fields=fields)
