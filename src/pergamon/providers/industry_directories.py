"""Company listings from industry directories: license registers, member lists, dealers and more.

``directories.find`` says which directories fit a trade and a place and contacts nobody.
``listings.search`` reads companies from the right ones in one shape. ``listings.get`` reads one
company again. The directories are data in ``data/industry_directories``. See
``industry_directory_entries.py`` for the model and ``industry_directory_readers.py`` for the reads.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from difflib import SequenceMatcher, get_close_matches
from itertools import combinations
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote, unquote, urlsplit

import httpx
from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator, model_validator

from pergamon.associations import canonical_tokens
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, PergamonError, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, note_errors
from pergamon.primitive_utils import parse_datetime, primitive_id
from pergamon.primitives import Dataset, Organization
from pergamon.prospect_identity import _is_platform_host, _is_toll_free, host, phone
from pergamon.providers.base import SourceAdapter
from pergamon.providers.directories import company_site
from pergamon.providers.industry_directory_entries import (
    TABLE_READERS,
    WEB_READERS,
    Asked,
    CatalogEntry,
    Column,
    Directory,
    Elsewhere,
    Kind,
    Place,
    asked_industry,
    catalog,
    closeness,
    country_code,
    directories,
    elsewhere,
    fact_name,
    fold,
    fold_county,
    is_group_of_another,
    is_wider,
    matched_industries,
    moving_words,
    names_the_trade,
    parse_place,
    plain_letters,
    region_code,
    region_of_postal,
    same_name,
)
from pergamon.providers.industry_directory_readers import (
    READERS,
    ROW_UPDATED,
    AllOf,
    Batch,
    Node,
    Not,
    NotEnded,
    Question,
    Reader,
    Row,
    Token,
    Uncounted,
    asked_parts,
    company_condition,
    dig,
    holds,
    industry_condition,
    matching,
    plain_text,
    read_day,
    rough_parts,
    squeezed,
    table_parts,
)
from pergamon.providers.utils import named_after

PROVIDER = "industry-directories"
_MANY_TRADES = 40
_FEW_TRADES = 3
_MOST_DIRECTORIES = 10
_FEW_ROWS = 1000
_MOST_NAMED = 20
_MOST_ADDING = 5
_CONTACTS = ("phone", "website")
_TABLE_READS = 5
# With checks left to do here, a bigger page finds enough fitting rows in one request.
_CHECKED_PAGE = 200
_MOST_ROWS = 1000
# A call that takes longer than a client waits is lost, so it stops and hands back a cursor.
_CALL_SECONDS = 45.0
# With the rows of other lists at hand, a slow list is not waited for any longer than this.
_SOON_SECONDS = 15.0
# With enough rows at hand for the whole answer, it is not waited for any longer than this.
_ENOUGH_SECONDS = 8.0
# A publisher that did not answer in time gets this much for a while, when other lists fit too.
_AGAIN_SECONDS = 4.0
_SLOW_FOR = 600.0
# Then the lists that did answer may fill up its share.
_FILL_SECONDS = 5.0
# One file is read whole and then kept, so it may take longer.
_FILE_SECONDS = 150.0
# Fields that a directory promises in `always` may be blank in some rows, but not in most.
_ALWAYS_ROWS = 5
_MOST_TRADES = 10

# An older name of a size that said more than the column does, its name now, and what it counts. A
# listing and its primitive keep both for a while. A short record shows the new one only.
_OLD_SIZES = {
    "trucks": (
        "power_units",
        "It counts trucks, tractors, buses, vans and limousines together, owned and leased.",
    ),
    "sales_usd": ("revenue", "The publisher names no currency or unit for it."),
}
# A size that is no size any more, the fact that holds it now, and why.
_OLD_NEEDS = {
    "size.revenue_2024": ("revenue_2024", "It is as published, because no unit is named for it."),
}

Listing = dict[str, JsonValue]

_INDUSTRY = (
    "Trade in plain words, such as electrical contractors or used car dealers, or a NAICS code."
)
_PLACE = (
    "One place: a state, city and state, ZIP or postal code, county and state, or country. "
    "Examples: Colorado, Loveland CO, 80537, Suffolk County, NY, Ontario or Lyon, France."
)
_NEEDS = (
    "Facts every company must have, such as phone, website, email, street, license or a size "
    "such as employees."
)
Need = Annotated[str, Field(min_length=2, max_length=40, pattern=r"^[A-Za-z][A-Za-z0-9_. -]*$")]
Status = Literal["readable", "elsewhere", "not_built", "script_only", "login", "blocked", "paid"]
# Lists that anyone can open, although Pergamon does not read them.
_OPEN = ("not_built", "script_only")


class _Options(BaseModel, extra="forbid"):
    @field_validator("*")
    @classmethod
    def no_control_signs(cls, value: Any) -> Any:
        if isinstance(value, str) and re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("Leave out line breaks and other control characters")
        return value


class FindOptions(_Options):
    industry: str | None = Field(default=None, min_length=2, max_length=100, description=_INDUSTRY)
    place: str | None = Field(default=None, min_length=2, max_length=100, description=_PLACE)
    needs: list[Need] = Field(default_factory=list, max_length=10, description=_NEEDS)
    query: str | None = Field(
        default=None, min_length=2, max_length=100, description="Words in the directory's name."
    )
    kind: Kind | None = Field(default=None, description="One kind of directory.")
    status: Status | None = Field(
        default=None,
        description=(
            "readable: listings.search reads it. elsewhere: another Pergamon source has the list. "
            "not_built, script_only, login, blocked and paid: known, but not read here."
            " script_only opens in a browser."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class SearchOptions(_Options):
    industry: str | None = Field(default=None, min_length=2, max_length=100, description=_INDUSTRY)
    directories: list[Annotated[str, Field(min_length=2, max_length=80)]] = Field(
        default_factory=list,
        max_length=_MOST_DIRECTORIES,
        description="Directory IDs from directories.find. Leave out to use the ones that fit.",
    )
    place: str | None = Field(default=None, min_length=2, max_length=100, description=_PLACE)
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Words in the company name. Every word must be in the name.",
    )
    needs: list[Need] = Field(default_factory=list, max_length=10, description=_NEEDS)
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = Field(
        default=None,
        max_length=20_000,
        description="next_cursor of the last reply. Keep every other option the same.",
    )

    @model_validator(mode="after")
    def check(self) -> SearchOptions:
        if not self.industry and not self.directories:
            raise ValueError("Give industry, directories or both")
        if self.query and not re.search(r"\w", self.query):
            raise ValueError("query needs a word")
        return self


class GetOptions(_Options):
    id: str = Field(
        min_length=4,
        max_length=1000,
        pattern=r"^[a-z0-9]+(-[a-z0-9]+)*:.+$",
        description="id of a listing from listings.search.",
    )


# ------------------------------------------------------------------- one row to one listing


def _texts(value: JsonValue | None, web: bool = False) -> list[str]:
    if isinstance(value, list):
        return [text for item in value for text in _texts(item, web)]
    text = plain_text(value)
    if text and web:
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())
    return [text] if text else []


def _source_value(row: Row, name: str) -> JsonValue | None:
    return row[name] if name in row else dig(row, name)


def _cells(row: Row, column: Column | None, *, web: bool) -> list[str]:
    """Every value of one column, cleaned as the entry says."""
    if column is None:
        return []
    # The address of a link stands in its tag, so an expression that asks for it gets the tags.
    tags = "href" in (column.pattern or "")
    strip = (web or column.html) and not tags
    parts = [_texts(_source_value(row, name), strip) for name in column.source]
    if web and tags:
        parts = [[html.unescape(text) for text in part] for part in parts]
    filled = [part for part in parts if part]
    if not filled:
        return []
    if len(column.source) == 1 or column.first:
        texts = filled[0]
    else:
        texts = [column.sep.join(part[0] for part in filled)]
    if column.split:
        texts = [piece.strip() for text in texts for piece in text.split(column.split)]
    return [clean for text in texts if (clean := _clean(text, column))]


def _clean(text: str, column: Column) -> str | None:
    if column.pattern:
        found = re.search(column.pattern, text)
        text = (found[1] or "").strip() if found else ""
        if any(name.endswith("@lines") for name in column.source):
            text = text.replace(" | ", " ")  # a name or a street printed on two lines
    text = column.values.get(text, text)
    if not text or text in column.blank:
        return None
    if "\\" in text:
        text = re.sub(r"\\(?=['\"\u2019])", "", text)  # some files write O\'Brien
    if column.pad and text.isdigit():
        text = text.zfill(column.pad)
    if column.date:
        day = read_day(text, column.date)
        return day.isoformat() if day else None
    if column.case == "title":
        text = re.sub(r"(?<!['\u2019])\b[a-z]", lambda m: m[0].upper(), text.lower())
    elif column.case:
        text = text.upper() if column.case == "upper" else text.lower()
    return column.template.replace("{}", text) if column.template else text


# Portals write 2027-06-30T00:00:00.000 or 2027-06-30 16:00:26.99+00, and a day in an Excel file
# comes as 2027-06-30 00:00:00.
_ISO_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ][\d:.]+(?:Z|[+-]\d{2}(?::?\d{2})?)?")
_ROLES = frozenset(
    "accounting accounts admin advertising billing bookings business care center clinic company "
    "contact contactus customercare customerservice desk dispatch enquiries enquiry estimates "
    "estimating events feedback frontdesk general hello help helpdesk hq info information "
    "inquiries inquiry jobs mail mailbox main marketing media membership news office operations "
    "orders parts press quotes reception receptionist rentals reservations sales salesteam service "
    "services shop store support team us web webmaster welcome accueil commercial compta "
    "direction secretariat ventas kontakt".split()
)
_FREE_MAIL = frozenset("aol comcast gmail hotmail icloud live msn outlook yahoo".split())


def company_email(text: str, name: str, site: str | None) -> str | None:
    """A mailbox of the company, such as info@. The mailbox of a person gives nothing."""
    found = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", text)
    if not found:
        return None
    address = found[0].lower().removeprefix("mailto:")
    local, _, domain = address.partition("@")
    plain = re.sub(r"[^a-z0-9]", "", local)
    if plain.rstrip("0123456789") in _ROLES or set(re.split(r"[._+-]", local)) & _ROLES:
        return address
    label = domain.split(".")[0]
    own = {re.sub(r"[^a-z0-9]", "", part.split(".")[0]) for part in (domain, site or "")}
    if plain in own and label not in _FREE_MAIL:
        return address
    # A first word alone can be a surname, as in Smith Movers. Two words are the company.
    tokens = canonical_tokens(name) or ("",)
    whole = "".join(tokens)
    if len(whole) >= 5 and plain.startswith(whole):
        return address
    return address if len(plain) > len(tokens[0]) + 1 and whole.startswith(plain) else None


def _phone(text: str, country: str | None) -> str | None:
    printed = re.sub(r"(?i)^tel:\s*", "", unquote(text)).strip()
    digits = phone(printed)
    if digits is None or not digits.strip("0"):
        return None
    if len(digits) == 10 and country in ("US", "CA"):
        return f"+1{digits}"
    return printed


def _runs(page: str, names: Sequence[str]) -> bool:
    """Whether a company runs the platform of this front page. Google Plumbing does not."""
    plain = (re.sub(r"[\W_]+", "", name.casefold()) for name in names)
    label = (host(page) or "").split(".")[0]
    ending = (
        r"(?:com|org|net)?(?:llc|inc|ltd|limited|corp|corporation|co|company|plc|bv|gmbh|group"
        r"|holdings?|pte|lp|sa|ag)*"
    )
    return any(
        named_after(page, [name]) and re.fullmatch(re.escape(label) + ending, own)
        for name, own in zip(names, plain, strict=True)
    )


def _website(
    text: str, own_hosts: Sequence[str], names: Sequence[str]
) -> tuple[str | None, str | None, str | None]:
    """The company's own site, its domain, and a page on another site that is printed instead."""
    address = text if re.match(r"(?i)https?://", text) else f"https://{text.lstrip('/')}"
    website, page = company_site(address, own_hosts)
    if page and _runs(page, names):
        return page, host(page), None
    site = host(website) if website else None
    # Many firms share the domain of a site builder, so it says nothing about which firm this is.
    return website, None if site and _is_platform_host(site) else site, page


def _size(text: str) -> JsonValue:
    plain = text.replace(",", "").strip()
    if re.fullmatch(r"\d+", plain):
        return int(plain)
    return float(plain) if re.fullmatch(r"\d+\.\d+", plain) else text


def key_id(entry: Directory, row: Row) -> str | None:
    """The publisher's own key. Parts are joined with ``|``."""
    web = entry.reader in WEB_READERS
    parts = [next(iter(_cells(row, column, web=web)), None) for column in entry.key_column]
    if None in parts:
        return None
    if not web:
        # The publisher finds the row only by the exact text, double blanks included.
        parts = [str(_source_value(row, column.source[0])) for column in entry.key_column]
    return "|".join(map(_packed, map(str, parts)))


def _packed(part: str) -> str:
    """A key that survives in an ID. Every blank that could get lost is written as a code."""
    part = part.replace("%", "%25").replace("|", "%7C")
    return re.sub(r"^\s+|\s+$|\s{2,}|[^\S ]", lambda found: quote(found[0]), part)


@dataclass(frozen=True)
class Built:
    listing: Listing
    personal_email: bool = False


# A name written the way a phone book writes people. No firm is called Example, Jane A DDS.
_LAST_FIRST = re.compile(
    r"(?i)(?:(?:de|del|la|las|los|da|dos|di|van|von|der|den|st\.?) ){0,3}"
    r"[a-z'\u2019-]{2,}(?: (?:jr|sr|ii|iii|iv)\.?)?, (?P<first>[a-z'\u2019-]{2,})"
    r"(?: [a-z]\.?)?(?:,? (?:dds|dmd|do|md|dc|od|dpm|dvm|cpa|esq|phd|rn|np|lcsw|pe|jr|sr|ii|iii|iv)"
    r"\.?)*"
)
# Words that follow a comma in the name of a firm, as in Cigar Box, The and Plumbing, Heating.
_AFTER_COMMA = frozenset(
    "the a an and inc incorporated llc lc ltd limited co company corp corporation lp llp lllp pa "
    "pc pllc plc psc sc sa srl gmbh ag bv nv ltda ltee inc. llc. ltd. co. corp. of at dba "
    "attorney attorneys bakery bar bath beer builders cafe catering center church cleaners clinic "
    "coffee construction consulting contractor contractors cooling deli design dining electric "
    "electrical engineers excavating farm farms food foods grill grocery hair hardware heating "
    "homes hospital hotel house hvac inn insurance kitchen landscaping lounge market motel nails "
    "painting parts pharmacy pizza plumbing pub repair restaurant roofing salon school service "
    "services shop siding spa spirits steel store supply tire tires towing trucking university "
    "wheels wine wines".split()
)


def is_person_name(name: str) -> bool:
    """The name is one person, last name first. Many registers mix them with firms."""
    found = _LAST_FIRST.fullmatch(name.strip())
    return found is not None and found["first"].casefold() not in _AFTER_COMMA


def _postal_code(text: str | None, country: str | None) -> str | None:
    """Some tables print 50849-9454 as 508499454 or with a blank."""
    if text and country == "US" and (found := re.fullmatch(r"(\d{5})[ -]?(\d{4})", text)):
        return f"{found[1]}-{found[2]}"
    return text


def build_listing(
    entry: Directory,
    row: Row,
    reader: Reader,
    *,
    columns: Mapping[str, Column] | None = None,
    key: str | None = None,
    asked: Mapping[str, Any] | None = None,
) -> Built | str:
    """One row in the common shape, or the reason why it is left out."""
    web = entry.reader in WEB_READERS
    held = entry.columns if columns is None else columns

    def cells(field_name: str) -> list[str]:
        return _cells(row, held.get(field_name), web=web)

    def one(field_name: str) -> str | None:
        text = next(iter(cells(field_name)), None)
        day = _ISO_TIME.fullmatch(text) if text else None
        return day[1] if day else text

    names = _cells(row, held.get("name", entry.name_column), web=web)
    if not names or not re.search(r"\w", names[0]):
        return "no_company_name"
    key = key or key_id(entry, row)
    if key is None:
        return "no_key"
    trade = _cells(row, held.get("trade_name", entry.trade_name_column), web=web)
    region, country = one("address.region"), one("address.country")
    alone = entry.country[0] if len(entry.country) == 1 else None
    placed = (region_code(region, alone) or region_code(region)) if region else None
    country = (country_code(country) or country) if country else None
    if placed and country in (None, placed[0]) and {placed[0], "WORLD"} & {*entry.country}:
        country, region = placed
    postal_code = _postal_code(one("address.postal_code"), country or alone)
    county = one("county")
    here = country in (None, *entry.country) and (county or entry.all_in != "county")
    known = entry.known_place if here else {}
    if region and region != known.get("region", region):
        known = {"country": known["country"]}  # The row says that this firm is elsewhere.
    country, region = country or known.get("country"), region or known.get("region")
    if region is None and postal_code:
        # The postal code names the state where the list has no column for it, or left it blank.
        found = region_of_postal(postal_code, entry.country)
        country, region = found if found and country in (None, found[0]) else (country, None)
    website, domain, web_page = _website(
        one("website") or "", (entry.host, entry.homepage), (*names, *trade)
    )
    printed_email = one("email")
    email = company_email(printed_email, names[0], domain) if printed_email else None
    # The US and Canada share one code, so a list of both needs no country on the row.
    dialed = country or (entry.country[0] if alone or {*entry.country} <= {"US", "CA"} else None)
    trades = _trades(entry, row, asked)
    number = [part.split(".")[1] for part in held if part.startswith("license.")]
    parts = [unquote(part) for part in key.split("|")]
    listing: Listing = {
        "id": f"{entry.id}:{key}",
        "directory": entry.id,
        "name": names[0],
        "trade_name": trade[0] if trade and fold(trade[0]) != fold(names[0]) else None,
        "website": website,
        "domain": domain,
        "web_page": web_page,
        "phone": _phone(one("phone") or "", dialed),
        "email": email,
        "address": {
            "street": one("address.street"),
            "city": (one("address.city") or known.get("city") or "").rstrip(" ,;"),
            "region": region,
            "postal_code": postal_code,
            "country": country,
        },
        "county": county,
        "industries": cast(JsonValue, trades),
        "bought_data": entry.bought or None,
        "services": cast(JsonValue, list(dict.fromkeys(cells("services")))),
        "license": {part: one(f"license.{part}") for part in number},
        "size": {
            name.removeprefix("size."): _size(text)
            for name in held
            if name.startswith("size.") and (text := one(name))
        },
        "manager": one("manager"),
        "parent": one("parent"),
        "facts": {
            name.removeprefix("facts."): cast(JsonValue, values if len(values) > 1 else values[0])
            for name in held
            if name.startswith("facts.") and (values := cells(name))
        },
        "source_url": one("source_url") or reader.row_url(entry, parts),
        # When the portal wrote the row or the table. That is no day on which a fact was checked.
        "row_updated_at": plain_text(row.get(ROW_UPDATED)),
        "table_updated_at": reader.table_updated(entry),
    }
    listing["size_note"] = " ".join(
        f"size.{old} is the older name of size.{_OLD_SIZES[old][0]}. {_OLD_SIZES[old][1]}"
        for old in _old_sizes(cast(dict[str, JsonValue], listing["size"]))
    )
    return Built(cast(Listing, _filled(listing)), bool(printed_email and not email))


def _old_sizes(size: Iterable[str]) -> list[str]:
    """The older names among these sizes that stand beside their new ones."""
    held = {*size}
    return [old for old, (new, _) in _OLD_SIZES.items() if {old, new} <= held]


def _asked_facts(needs: Iterable[str]) -> list[str]:
    """The facts asked for, each once and under the name that a listing has now."""
    names = map(fact_name, needs)
    return list(dict.fromkeys(_OLD_NEEDS.get(name, (name,))[0] for name in names))


def _filled(value: Any) -> Any:
    """Leave out what the source does not give, so an absent field always means no value."""
    if isinstance(value, dict):
        kept = {name: _filled(item) for name, item in value.items()}
        return {name: item for name, item in kept.items() if item not in (None, "", [], {})}
    return value


def _trades(
    entry: Directory, row: Row, asked: Mapping[str, Any] | None
) -> list[dict[str, JsonValue]]:
    """The trades of this row, the asked one first. Without marks on it the question decides."""
    if entry.tells_trades:
        fits = {}
        for code, industry in entry.industries.items():
            node = industry_condition(industry)
            # The table found the row by its own rules, and many do not count a blank at the end.
            if node is None or holds(node, row, loose=True):
                fits[code] = industry
    else:
        whole = {code: ind for code, ind in entry.industries.items() if not ind.where}
        fits = {**whole, **(asked or {})}
    # The trade of the question first, because many firms chose five or more.
    first = sorted(fits.items(), key=lambda trade: trade[0] not in (asked or {}))
    return [{"naics": code, "words": industry.label} for code, industry in first]


# --------------------------------------------------------------- checks the publisher left to us


def _fits(listing: Listing, asked: Question, unsent: Iterable[str]) -> str | None:
    """The first part of the question that a listing fails, or nothing."""
    address = cast(dict[str, str], listing.get("address") or {})
    place = asked.place
    for part in unsent:
        if part == "query":
            text = plain_letters(f"{listing['name']} {listing.get('trade_name') or ''}")
            if not all(plain_letters(word) in text for word in asked.words):
                return "other_name"
        elif part.startswith("needs "):
            if not has_fact(listing, part.removeprefix("needs ")):
                return "missing_needed_fact"
        elif place and part == "city":
            if not address.get("city"):
                return "no_place"
            if same_name(address["city"]) not in place.city_names:
                return "other_place"
        elif place and part == "county":
            if not listing.get("county"):
                return "no_place"
            if fold_county(str(listing["county"])) != fold_county(place.county or ""):
                return "other_place"
        elif place and part == "postal_code":
            if not address.get(part):
                return "no_place"
            if not squeezed(address[part]).startswith(squeezed(place.postal_code or "")):
                return "other_place"
        elif place and part in ("region", "country"):
            held = address.get(part)
            same_region = place.region and address.get("region") == place.region
            if held is None and part == "country" and same_region:
                continue
            if not held:
                return "no_place"
            if held.casefold() != (getattr(place, part) or "").casefold():
                return "other_place"
    return None


def has_fact(listing: Listing, fact: str) -> bool:
    if fact in ("street", "city", "region", "postal_code", "country"):
        return bool(cast(dict[str, str], listing.get("address") or {}).get(fact))
    if fact.startswith("size."):
        return fact.removeprefix("size.") in cast(dict[str, Any], listing.get("size") or {})
    if fact == "size" or fact in listing:
        return bool(listing.get(fact))
    return any(
        fact in cast(dict[str, Any], listing.get(group) or {}) for group in ("size", "facts")
    )


_STREET_WORDS = {
    "avenue": "ave",
    "boulevard": "blvd",
    "circle": "cir",
    "court": "ct",
    "drive": "dr",
    "east": "e",
    "highway": "hwy",
    "lane": "ln",
    "north": "n",
    "parkway": "pkwy",
    "place": "pl",
    "road": "rd",
    "south": "s",
    "street": "st",
    "suite": "ste",
    "west": "w",
}


_LEGAL_ENDINGS = frozenset(("llc", "inc", "lp", "llp", "pc", "pllc", "co", "ltd", "corp", "pa"))


def _name_words(name: str) -> tuple[str, ...]:
    """The words of a name without its legal form, also when that is written as L.L.C."""
    words: list[str] = []
    single = False
    for word in canonical_tokens(name):
        if single and len(word) == 1:
            words[-1] += word
        else:
            words.append(word)
        single = len(word) == 1
    while len(words) > 1 and words[-1] in _LEGAL_ENDINGS:
        words.pop()
    return tuple(words)


def _close_names(left: Listing, right: Listing) -> bool:
    """The same words, all words of the shorter name, or nearly the same letters."""

    def names(listing: Listing) -> list[tuple[str, ...]]:
        given = (listing["name"], listing.get("trade_name"))
        return [tokens for name in given if name and (tokens := _name_words(str(name)))]

    for a in names(left):
        for b in names(right):
            short, long = sorted((set(a), set(b)), key=len)
            if short == long or (short <= long and (len(short) > 1 or len(min(short)) > 4)):
                return True
            if SequenceMatcher(None, " ".join(a), " ".join(b)).ratio() >= 0.88:
                return True
    return False


_UNITS = frozenset(("ste", "unit", "apt", "bldg", "building", "fl", "floor", "rm", "room"))


def _street_line(listing: Listing) -> str | None:
    """House number and street without the suite. A post box says nothing about the place."""
    street = cast(dict[str, str], listing.get("address") or {}).get("street") or ""
    text = re.sub(r"#.*", "", street.casefold())
    if not re.search(r"\d", text) or re.match(r"\W*p\.? ?o\.? ?box\b", text):
        return None
    words = [_STREET_WORDS.get(word, word) for word in re.findall(r"[a-z0-9]+", text)]
    end = next((n for n, word in enumerate(words) if n > 1 and word in _UNITS), len(words))
    return " ".join(words[:end])


def add_possible_matches(listings: Sequence[Listing]) -> list[Listing]:
    """Point rows that may be one company at each other, and put them side by side with the
    fullest row first. Rows are never joined."""
    groups: dict[tuple[str, ...], list[int]] = {}
    lines = [_street_line(listing) for listing in listings]
    phones = [phone(str(listing.get("phone") or "")) for listing in listings]
    for index, listing in enumerate(listings):
        digits = phones[index]
        if digits and not _is_toll_free(digits):
            groups.setdefault(("phone", digits), []).append(index)
        address = cast(dict[str, str], listing.get("address") or {})
        city, postal = same_name(address.get("city") or ""), address.get("postal_code")
        if lines[index] and postal:
            postal = postal.replace(" ", "").upper()
            postal = postal[:5] if re.match(r"\d{5}", postal) else postal
            groups.setdefault(("street", str(lines[index]), postal), []).append(index)
        # The same name in one city or the same website is enough to look twice, as long as the
        # street and the phone do not differ. Shops of a chain share the name and the site only.
        if city:
            for given in {listing["name"], listing.get("trade_name")} - {None}:
                if words := _name_words(str(given)):
                    region = address.get("region") or ""
                    groups.setdefault(("name", *words, city, region), []).append(index)
        if domain := listing.get("domain"):
            groups.setdefault(("domain", str(domain)), []).append(index)
    pairs: dict[int, set[int]] = {}
    signs: dict[tuple[int, int], list[str]] = {}
    for (kind, *_), members in groups.items():
        for first, second in combinations(members, 2):
            if kind in ("name", "domain") and any(
                None not in (held[first], held[second]) and held[first] != held[second]
                for held in (lines, phones)
            ):
                continue
            if kind == "name" or _close_names(listings[first], listings[second]):
                pairs.setdefault(first, set()).add(second)
                pairs.setdefault(second, set()).add(first)
                for pair in ((first, second), (second, first)):
                    signs.setdefault(pair, []).append(kind)
    for index, others in pairs.items():
        listings[index]["possible_matches"] = [listings[n]["id"] for n in sorted(others)]
    for index, others in pairs.items():
        same = [
            (listings[n], signs[index, n])
            for n in sorted(others)
            if _is_same_company(listings[index], listings[n], signs[index, n])
        ]
        unsure = _unsure_signs(listings, index, lines, phones) if same else set()
        if added := _facts_of_others(listings[index], same, unsure):
            listings[index]["from_other_lists"] = added
    ordered: list[int] = []
    for index in range(len(listings)):
        if index not in ordered:
            family, new = {index}, {index}
            while new := {n for one in new for n in pairs.get(one, ())} - family:
                family |= new
            ordered += sorted(family, key=lambda n: (*_fullness(listings[n]), n))
    return [listings[n] for n in ordered]


def _unsure_signs(
    listings: Sequence[Listing],
    index: int,
    lines: Sequence[str | None],
    phones: Sequence[str | None],
) -> set[str]:
    """The signs of a row that do not tell which branch of its company it is about.

    A phone does not when it stands at two streets. A website does not when the company has two
    streets or two local phones. Only rows that can be in the same city count."""
    here, names = listings[index], _exact_names(listings[index])
    near = [
        n
        for n, row in enumerate(listings)
        if not _other_city(here, row)
        and (names & _exact_names(row) or _shares_a_sign(here, row, phones[index], phones[n]))
    ]
    local = {digits for n in near if (digits := phones[n]) and not _is_toll_free(digits)}
    unsure = set()
    if len(local) > 1 or len({lines[n] for n in near} - {None}) > 1:
        unsure.add("domain")
    if len({lines[n] for n in near if phones[n] == phones[index]} - {None}) > 1:
        unsure.add("phone")
    return unsure


def _shares_a_sign(left: Listing, right: Listing, one: str | None, other: str | None) -> bool:
    same_site = left.get("domain") is not None and left.get("domain") == right.get("domain")
    return (same_site or (one is not None and one == other)) and _close_names(left, right)


_ADDED_FACTS = ("phone", "website", "email", "street")


def _is_same_company(left: Listing, right: Listing, signs: Sequence[str]) -> bool:
    """Safe enough to show a fact of the other row: two lists give one name, not a close one, and
    one phone, street or website. A name in one city alone is not enough."""
    if left["directory"] == right["directory"] or not {"phone", "street", "domain"} & {*signs}:
        return False
    return bool(_exact_names(left) & _exact_names(right))


def _exact_names(listing: Listing) -> set[frozenset[str]]:
    given = (listing["name"], listing.get("trade_name"))
    return {frozenset(words) for name in given if name and (words := _name_words(str(name)))}


def _facts_of_others(
    listing: Listing, same: Sequence[tuple[Listing, Sequence[str]]], unsure: set[str]
) -> dict[str, JsonValue]:
    """Ways to reach a company that only the other lists have. Two lists that differ give none.
    ``unsure`` are the signs that do not tell which branch this is."""
    added: dict[str, JsonValue] = {}
    line = _street_line(listing)
    for fact in _ADDED_FACTS:
        if has_fact(listing, fact):
            continue
        found: dict[str, dict[str, JsonValue]] = {}
        for other, signs in same:
            # A branch in another street or city has its own phone. The website is the same.
            there = _street_line(other)
            elsewhere = None not in (line, there) and line != there
            # The same shop can be written with its suburb, so one street outweighs two cities.
            elsewhere = elsewhere or ("street" not in signs and _other_city(listing, other))
            # A phone or website of two branches does not tell which one the other row is about.
            elsewhere = elsewhere or not {"phone", "street", "domain"} & {*signs} - unsure
            if not has_fact(other, fact) or (fact != "website" and elsewhere):
                continue
            value = other["address"] if fact == "street" else other[fact]
            # One value can be written in two ways.
            plain = {"website": other.get("domain"), "street": there}.get(fact) or value
            on = ["name", *("website" if sign == "domain" else sign for sign in signs)]
            shown = {"value": value, "listing": other["id"]}
            shown["matched_on"] = cast(JsonValue, list(dict.fromkeys(on)))
            found.setdefault(str(plain), shown)
        if len(found) == 1:
            [shown] = found.values()
            added["address" if fact == "street" else fact] = cast(JsonValue, shown)
    return added


def _other_city(left: Listing, right: Listing) -> bool:
    here, there = (
        same_name(str(cast(dict[str, str], x.get("address") or {}).get("city") or ""))
        for x in (left, right)
    )
    return bool(here and there) and here != there


def _fullness(listing: Listing) -> tuple[int, int, int]:
    """Lowest for the row that says most: ways to reach the company, then size, then the rest."""
    contacts = sum(has_fact(listing, fact) for fact in ("phone", "website", "email", "street"))
    groups = (listing.get(name) for name in ("address", "license", "facts", "size"))
    said = listing.keys() - {"row_updated_at", "table_updated_at", "size_note"}
    held = sum(len(group) for group in groups if isinstance(group, dict)) + len(said)
    held -= len(_old_sizes(cast(dict[str, JsonValue], listing.get("size") or {})))
    return (-contacts, -has_fact(listing, "size"), -held)


# ------------------------------------------------------------------------ reading a directory


@dataclass
class State:
    """How far one directory was read, kept in the cursor."""

    token: Token | None = None
    begun: bool = False
    done: bool = False
    total: int | None = None
    people: int | None = None
    last: str | None = None

    def packed(self) -> list[JsonValue]:
        return [self.token, self.begun, self.total, self.people, self.last]

    @classmethod
    def unpacked(cls, value: list[Any], reader: Reader) -> State:
        token, begun, total, people, last = value
        counts = all(n is None or (type(n) is int and n >= 0) for n in (total, people))
        named = last is None or isinstance(last, str)
        if not (isinstance(begun, bool) and counts and named and reader.fits(token)):
            raise ValueError("Not a position that this provider wrote")
        return cls(token, begun, False, total, people, last)


@dataclass
class Read:
    """What this call got from one directory."""

    entry: Directory
    state: State
    industries: dict[str, Any] = field(default_factory=dict)
    question: Question = field(default_factory=Question)
    listings: list[Listing] = field(default_factory=list)
    left_out: Counter[str] = field(default_factory=Counter)
    checked_here: set[str] = field(default_factory=set)
    rough: bool = False
    wider: list[str] = field(default_factory=list)
    fit: str | None = None
    urls: list[str] = field(default_factory=list)
    reads: int = 0
    where: str | None = None
    error: PergamonError | None = None
    skipped: str | None = None
    uncounted: Uncounted | None = None
    personal_emails: int = 0
    late: bool = False
    clock: asyncio.Timeout | None = None

    @property
    def most_reads(self) -> int:
        web = self.entry.reader in WEB_READERS
        return self.entry.pages.max_per_call if web else _TABLE_READS


def _check_always(entry: Directory, built: Sequence[Listing]) -> None:
    """A layout that changed often still gives rows, only with holes in them."""
    if len(built) < _ALWAYS_ROWS:
        return
    for fact in entry.always:
        name = fact_name(fact)
        # A page on another site shows that the column is still there.
        shown = ("website", "web_page") if name == "website" else (name,)
        missing = sum(not any(has_fact(listing, one) for one in shown) for listing in built)
        if missing > len(built) / 2:
            raise UpstreamError(
                f"{entry.name} no longer gives {fact} for most companies. The layout changed, so "
                "its rows were not used."
            )


async def collect(
    read: Read, reader: Reader, want: int, most: int | None = None, seconds: float | None = None
) -> None:
    """Read pages until ``want`` more listings fit, the list ends or this call read enough."""
    began, at = read.reads, time.monotonic()
    try:
        async with asyncio.timeout(seconds) as read.clock:
            await _collect(read, reader, want, most or read.most_reads)
    except TimeoutError:
        read.late = True
        # With some pages read, the cursor goes on from there.
        if read.reads == began and not read.listings:
            name = read.entry.id
            slow = f"{read.entry.name} took more than {time.monotonic() - at:.0f} seconds"
            if read.entry.reader == "table_file" and seconds != _FILE_SECONDS:
                slow += (
                    f". It is one large file. Name {name} alone in directories, and it gets "
                    f"{_FILE_SECONDS:.0f} seconds. A running server goes on loading it, so asking "
                    "again can be enough"
                )
            elif seconds == _CALL_SECONDS and time.monotonic() - at < _CALL_SECONDS - 1:
                slow += (
                    f". Name {name} alone in directories, and it gets {_CALL_SECONDS:.0f} seconds"
                )
            read.error = UpstreamError(slow)
    except PergamonError as exc:
        read.error = exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        read.error = UpstreamError(f"{read.entry.name} could not be reached: {type(exc).__name__}")
    except (ValidationError, RecursionError):
        read.error = InvalidOptions(f"This question is too long for {read.entry.name}")


async def _collect(read: Read, reader: Reader, want: int, most: int) -> None:
    entry, state, asked = read.entry, read.state, read.question
    goal = len(read.listings) + want
    seen = {str(listing["id"]) for listing in read.listings} | {state.last or ""}
    # A file is read whole, so its rows are joined already.
    rows_for_one = 10.0 if entry.repeats and entry.reader != "table_file" else 1.0
    while len(read.listings) < goal and not state.done and read.reads < most:
        size = min(_MOST_ROWS, int((goal - len(read.listings)) * rows_for_one + 0.99))
        batch = await reader.read(
            entry, asked, state.token, max(size, _CHECKED_PAGE) if read.checked_here else size
        )
        read.reads += 1
        read.urls.append(batch.url)
        read.where = batch.where
        read.checked_here |= _unsent(entry, asked, batch)
        read.rough = any(not part.startswith("needs ") for part in read.checked_here)
        if not state.begun:
            state.begun, state.total, state.people = True, batch.total, batch.people
            read.uncounted = batch.uncounted
        before = len(read.listings)
        _take(read, reader, batch, goal, seen)
        # A table with many rows for one company needs larger pages to show as many companies.
        found = len(read.listings) - before
        rows_for_one = max(rows_for_one, len(batch.rows) / max(found, 1))


def _unsent(entry: Directory, asked: Question, batch: Batch) -> set[str]:
    """Parts of the question that must be checked here, also when a table has no column for them."""
    if entry.reader in WEB_READERS:
        return {*batch.unsent}
    here = asked_parts(entry, asked) - table_parts(entry, asked).keys()
    return {*batch.unsent} | here | rough_parts(entry, asked)


def _take(read: Read, reader: Reader, batch: Batch, goal: int, seen: set[str]) -> None:
    entry, state = read.entry, read.state
    raw = table_parts(entry, replace(read.question, newest=batch.newest))
    if entry.reader in WEB_READERS:
        raw["active"] = _web_current(entry, read.question)
    checks = {n: raw[n] for n in ("active", "industry") if n in batch.unsent and n in raw}
    rule = company_condition(entry)
    firms = [rule is None or holds(rule, row) for _, row in batch.rows]
    built = [build_listing(entry, row, reader, asked=read.industries) for _, row in batch.rows]
    pairs = zip(built, firms, strict=True)
    good = [item.listing for item, firm in pairs if firm and isinstance(item, Built)]
    # A table can have a few rows without a name. A page without any name has changed.
    if any(firms) and not good and (entry.reader in WEB_READERS or sum(firms) >= _ALWAYS_ROWS):
        raise UpstreamError(
            f"None of the {len(batch.rows)} rows of {entry.name} had a company name and a key, so "
            "they could not be read. The layout may have changed."
        )
    _check_always(entry, good)
    # The publisher knows if a cell is filled, not if it holds a usable phone or mailbox.
    needs = {f"needs {need}" for need in read.question.needs}
    unsent = sorted((_unsent(entry, read.question, batch) | needs) - checks.keys())
    # A fact is missed only on a row that fits in every other way.
    unsent.sort(key=lambda part: part.startswith("needs "))
    for (token, row), item, firm in zip(batch.rows, built, firms, strict=True):
        if len(read.listings) >= goal:
            state.token = token
            return
        if failed := [name for name, node in checks.items() if not holds(node, _shown(entry, row))]:
            read.left_out["not_current" if "active" in failed else "other_industry"] += 1
            continue
        if not firm or (isinstance(item, Built) and is_person_name(str(item.listing["name"]))):
            read.left_out["people"] += 1
            continue
        if isinstance(item, str):
            read.left_out[item] += 1
            continue
        if reason := _fits(item.listing, read.question, unsent):
            read.left_out[reason] += 1
            continue
        found = str(item.listing["id"])
        if found in seen:
            read.left_out["repeated"] += 1
            continue
        seen.add(found)
        state.last = found
        read.personal_emails += item.personal_email
        read.listings.append(item.listing)
    state.token, state.done = batch.next, batch.next is None


def _web_current(entry: Directory, asked: Question) -> Node:
    """What a current row of a web page passes. Its days are read as the entry says."""
    days = [(entry.active_until, False), (entry.active_from, True)]
    named = [
        NotEnded(_DAY.format(column.source[0]), None, asked.today, begins)
        for column, begins in days
        if column
    ]
    words: list[Node] = [
        matching(name, texts)
        for name, texts in moving_words(entry.active_words, asked.today).items()
    ]
    words += [
        Not(matching(name, texts))
        for name, texts in moving_words(entry.not_words, asked.today).items()
    ]
    return AllOf((*entry.current(asked.today), *words, *named))


_DAY = "day of {}"


def _shown(entry: Directory, row: Row) -> Row:
    if entry.reader in TABLE_READERS:
        return row
    days = [column for column in (entry.active_until, entry.active_from) if column]
    found = {_DAY.format(c.source[0]): next(iter(_cells(row, c, web=True)), None) for c in days}
    return {**row, **found}


_BOUGHT = (
    "The publisher bought or copied these rows from a data company. The trade is a guess, so a law "
    "firm can stand under nursing homes. Staff and sales are estimates."
)
_LEFT_OUT = {
    "people": "people, not companies",
    "no_company_name": "no company name",
    "no_key": "no key of the publisher",
    "not_current": "no longer current",
    "other_industry": "another trade",
    "other_name": "another name",
    "other_place": "another place",
    "no_place": "no place on the row",
    "missing_needed_fact": "without a fact you asked for",
    "repeated": "the same row again",
}


def _wider_note(read: Read) -> str | None:
    if not read.wider or read.skipped:
        return None
    return (
        f"It lists {', '.join(read.wider[:3])}. That holds other trades too, and nothing on a row "
        "tells them apart."
    )


def _report(read: Read) -> dict[str, JsonValue]:
    entry, state = read.entry, read.state
    status = (
        "skipped"
        if read.skipped
        else "failed"
        if read.error
        else "read"
        if state.begun
        else "not_started"
    )
    people = (state.people or 0) + read.left_out["people"]
    out = Counter(read.left_out)
    out.pop("people", None)
    report: dict[str, JsonValue] = {
        "id": entry.id,
        "name": entry.name,
        "publisher": entry.publisher,
        "homepage": entry.homepage,
        "status": status,
        "trades": cast(JsonValue, [ind.label for ind in read.industries.values()][:_MOST_TRADES]),
        "wider_trade": _wider_note(read),
        "trade_fit": read.fit if not (read.wider or read.skipped) else None,
        "returned": len(read.listings),
        # The publisher cannot count what is only checked here.
        "publisher_total": None if read.rough else state.total,
        "rows_to_check": state.total if read.rough else None,
        "people_left_out": people or None,
        "left_out": {_LEFT_OUT[reason]: count for reason, count in sorted(out.items())},
        "personal_emails_left_out": read.personal_emails or None,
        "checked_here": cast(JsonValue, sorted(read.checked_here)),
        "read_to_the_end": state.done if status == "read" else None,
        "read_up_to": read.where if not state.done else None,
        "pages_read": read.reads if entry.reader in WEB_READERS and read.reads else None,
        "does_not_have": cast(JsonValue, entry.lacks()),
        "bought_data": _BOUGHT if entry.bought else None,
        "limits": entry.limits,
        "error": read.error.message if read.error else read.skipped,
    }
    if state.total == 0:
        report["rows_to_check" if read.rough else "publisher_total"] = 0
    kept = {name: value for name, value in report.items() if value not in (None, [], {})}
    return kept | {"returned": len(read.listings)}


# ---------------------------------------------------------------------------- the provider


class IndustryDirectoriesAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(
        self,
        settings: Settings,
        http: HttpGateway,
        entries: Callable[[], Mapping[str, Directory]] = directories,
    ) -> None:
        self._settings = settings
        self._http = http
        self._entries = entries
        self._readers: dict[str, Reader] = {}
        # Publishers that did not answer in time, and until when that counts.
        self._slow: dict[str, float] = {}
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Industry directories",
            description=(
                "Lists of companies in one trade: license registers, association member lists, "
                "certified firms and dealers, read from their publishers in one shape."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license="See the license of each directory",
            attribution="The publisher of each directory",
            capabilities=(
                CapabilityDescriptor(
                    id="directories.find",
                    summary=(
                        "Which directories list companies in a trade and place, such as licensed "
                        "electricians, car dealers or association members, and what each one "
                        "holds. Contacts nobody."
                    ),
                    input_model=FindOptions,
                ),
                CapabilityDescriptor(
                    id="listings.search",
                    summary=(
                        "List companies in a trade and place from license registers, member lists "
                        "and dealer lists, with address, license, phone and website when the "
                        "directory gives them."
                    ),
                    input_model=SearchOptions,
                ),
                CapabilityDescriptor(
                    id="listings.get",
                    summary=(
                        "Read one company listing again by its ID, with every fact that its "
                        "directory gives."
                    ),
                    input_model=GetOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def reader(self, entry: Directory) -> Reader:
        if entry.reader not in self._readers:
            self._readers[entry.reader] = READERS[entry.reader](self._settings, self._http)
        return self._readers[entry.reader]

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, FindOptions):
            return find(self._entries(), options)
        if isinstance(options, SearchOptions):
            return await self._search(options)
        if isinstance(options, GetOptions):
            return await self._one(options.id)
        raise UpstreamError(f"{self.provider_id} has no operation {capability_id}")

    # Search

    async def _search(self, options: SearchOptions) -> AdapterResult:
        reads, spare, unfit, near = self._chosen(options)
        if options.cursor:
            self._resume(options, reads)
        await self._fill(reads, options.limit)
        failed = [read for read in reads if read.error]
        note_errors(read.error for read in reads if read.error)
        tried = [read for read in reads if read.reads or read.error]
        closest: dict[str, JsonValue] | None = None
        if options.industry and not options.directories and not any(r.listings for r in reads):
            asked, question = asked_industry(options.industry), reads[0].question
            closest = _nearest(
                self._entries().values(), asked, question.place, question.needs, near
            )
        if failed and len(failed) == len(tried) and not any(read.listings for read in tried):
            _raise_all(failed, closest)
        listings = [listing for read in reads for listing in read.listings]
        listings = add_possible_matches(listings)
        going = [read for read in reads if not read.state.done and not read.skipped]
        cursor = _pack(options, reads) if going else None
        # A failed directory stays open, so the cursor asks it again.
        complete = not (going or spare or unfit or any(read.skipped for read in reads))
        data: dict[str, JsonValue] = {
            "listings": cast(JsonValue, listings),
            "count": len(listings),
            "complete": complete,
            "directories": [_report(read) for read in reads],
        }
        if spare:
            data["other_directories"] = [entry.id for entry in spare[:_MOST_NAMED]]
            data["other_directories_count"] = len(spare)
            data["would_add"] = cast(JsonValue, _would_add(spare))
        if near:
            data["related_directories"] = near
        if unfit:
            data["cannot_answer"] = dict(sorted(unfit.items())[:_MOST_NAMED])
            data["cannot_answer_count"] = len(unfit)
        notes = _notes(reads, spare, unfit, near, listings, cursor)
        notes += _old_name_notes(reads, options.needs)
        if options.industry and not options.directories:
            asked, place = asked_industry(options.industry), reads[0].question.place
            needs = reads[0].question.needs
            if place and (far := _too_far(self._entries().values(), asked, place)):
                data["lists_of_other_towns"] = cast(JsonValue, far[:_MOST_ADDING])
                notes.append(
                    f"{len(far)} lists of this trade are about towns too far from {place.text} and "
                    "were not read. See lists_of_other_towns, and name one in directories to read "
                    "it anyway."
                )
            if served := _served(asked, place, needs)[:_MOST_ADDING]:
                data["other_sources"] = [_source(source, place, needs) for _, source in served]
                notes.append(
                    "other_sources list this trade too and were not read. Each names its call."
                )
            if known := sum(score > 1 for _, score in _unread(asked, place)):
                notes.append(
                    f"{known} more lists of this trade are known, and Pergamon does not read them. "
                    'See directories.find with status "not_built" or "script_only".'
                )
        if closest and not cursor:
            data["closest"] = closest
            notes.append(_told(closest))
        if notes:
            data["notes"] = cast(JsonValue, notes)
        used = [read.entry for read in reads if read.urls]
        given = {read.entry.id: read.entry for read in reads}
        lost = any(read.left_out["missing_needed_fact"] for read in reads)
        alone = len(reads) == 1 and not (reads[0].rough or lost or spare)
        total = reads[0].state.total if alone else None
        return AdapterResult(
            data=data,
            source_urls=list(dict.fromkeys(url for read in reads for url in read.urls)),
            page=Page(next_cursor=cursor, total=total),
            primitives=[_organization(row, given[str(row["directory"])]) for row in listings],
            license=_joined(entry.license for entry in used),
            attribution=_joined(entry.publisher for entry in used),
            cache_ttl_seconds=0 if failed else None,
            # A count that is too slow every time is no failure. Asking again brings no more.
            partial=bool(failed) or any(read.uncounted is Uncounted.FAILED for read in reads),
        )

    def _chosen(
        self, options: SearchOptions
    ) -> tuple[list[Read], list[Directory], dict[str, str], dict[str, JsonValue]]:
        """The directories to read, more that fit, why others of this trade cannot answer, and
        directories of a wider or a nearby trade."""
        entries = self._entries()
        place = parse_place(options.place) if options.place else None
        asked = asked_industry(options.industry) if options.industry else None
        needs = tuple(_asked_facts(options.needs))
        words = tuple(re.findall(r"[\w'\u2019&.-]*\w", options.query or ""))
        spare: list[Directory] = []
        unfit: dict[str, str] = {}
        near: dict[str, JsonValue] = {}
        if options.directories:
            picked = [_entry(entries, name) for name in dict.fromkeys(options.directories)]
        else:
            assert asked is not None
            ranked = _ranked(entries.values(), asked, place, needs)
            where = f" in {place.text}" if place else ""
            picked = [entry for score, entry in ranked if score > 1]
            loose = [entry for score, entry in ranked if score == 1]
            if any(score > 3 and _why_not(e, place, needs) is None for score, e in ranked):
                # With lists of this very trade at hand, a list next to it only adds wrong firms.
                other = [
                    entry
                    for score, entry in ranked
                    if score == 2 and not asked.by_code and not names_the_trade(entry, asked)
                ]
                picked = [entry for entry in picked if entry not in other]
                loose = other + loose
            if not picked:
                # A list of all contractors holds roofers. A list of hotels holds no managers.
                picked = [entry for entry in loose if _is_wide_answer(entry, asked)]
            near = {
                entry.id: cast(JsonValue, _trade_names(entry, asked)[:3])
                for entry in loose
                if entry not in picked and _why_not(entry, place, needs) is None
            }
            near = dict(list(near.items())[:_MOST_NAMED])
            if not picked:
                closest = _nearest(entries.values(), asked, place, needs, near)
                raise InvalidOptions(
                    f"No readable directory lists {asked.text}{where}. {_told(closest)}",
                    details=closest,
                )
            fit = [e for e in picked if _why_not(e, place, needs) is None]
            if fit:
                unfit = {e.id: str(_why_not(e, place, needs)) for e in picked if e not in fit}
                picked = fit
            away = [entry for entry in picked if _is_about_another(entry, place)]
            if away and len(away) < len(picked):
                picked = [entry for entry in picked if entry not in away]
            else:
                away = []
            picked, spare = picked[:_MOST_DIRECTORIES], picked[_MOST_DIRECTORIES:] + away
        reads = []
        for entry in picked:
            read = Read(entry, State())
            if asked:
                score, read.industries = matched_industries(entry, asked)
                read.fit = _FIT.get(score)
                if any(trade.mixed for trade in read.industries.values()):
                    read.fit = _MIXED
                if not score:
                    trades = ", ".join(ind.label for ind in entry.industries.values())
                    read.skipped = f"It does not list {asked.text}. It lists {trades}."[:400]
                read.wider = _wider(entry, asked)
            read.skipped = read.skipped or _why_not(entry, place, needs)
            read.question = Question(
                industries=tuple(read.industries.values()), place=place, words=words, needs=needs
            )
            reads.append(read)
        if all(read.skipped for read in reads):
            reasons = " ".join(f"{read.entry.id}: {read.skipped}" for read in reads)
            found: dict[str, JsonValue] | None = None
            if asked and not options.directories:
                found = _nearest(entries.values(), asked, place, needs, near)
                reasons += f" {_told(found)}"
            raise InvalidOptions(
                f"None of these directories can answer this. {reasons}", details=found
            )
        return reads, spare, unfit, near

    async def _fill(self, reads: Sequence[Read], limit: int) -> None:
        """Give each directory a share first, then hand spare room to those with more."""
        waiting = [read for read in reads if not read.skipped and not read.state.done]
        shares = _shares([read.entry for read in waiting], limit)
        soon = time.monotonic() + (_SOON_SECONDS if len(waiting) > 1 else _CALL_SECONDS)
        tasks = {}
        for read, want in zip(waiting, shares, strict=True):
            if want:
                # Nobody waits longer for one large file when other directories answered.
                alone = len(waiting) == 1 and read.entry.reader == "table_file"
                seconds = _FILE_SECONDS if alone else _CALL_SECONDS
                if len(waiting) > 1 and self._slow.get(read.entry.host, 0.0) > time.monotonic():
                    seconds = _AGAIN_SECONDS
                read.question = replace(read.question, ends=None if alone else soon)
                reading = collect(read, self.reader(read.entry), want, seconds=seconds)
                tasks[asyncio.create_task(reading)] = read
        try:
            await _until_enough(tasks, soon if len(waiting) > 1 else None, limit)
        finally:
            for task in tasks:
                task.cancel()
        for read in tasks.values():
            # A large file goes on loading, so it is not slow the next time.
            if read.late and not read.listings and read.entry.reader != "table_file":
                self._slow[read.entry.host] = time.monotonic() + _SLOW_FOR
            elif not read.late:
                self._slow.pop(read.entry.host, None)
        ends = max(soon, time.monotonic()) + _FILL_SECONDS
        # Room that a list left free goes to a list with a phone or website first. A list that gave
        # nothing yet is read further only when no list gave anything, because it can be long.
        giving = [read for read in waiting if read.listings] or waiting
        for read in sorted(giving, key=lambda read: not _reaches(read.entry)):
            room = limit - sum(len(item.listings) for item in waiting)
            left = ends - time.monotonic()
            if room > 0 and left > 1 and read.error is None and not read.state.done:
                read.question = replace(read.question, ends=ends)
                await collect(read, self.reader(read.entry), room, seconds=left)

    def _resume(self, options: SearchOptions, reads: list[Read]) -> None:
        unreadable = InvalidOptions("This cursor cannot be read. Start again without it.")
        try:
            held = json.loads(base64.urlsafe_b64decode(options.cursor or ""))
            same, order = held["v"] == 1 and held["q"] == _fingerprint(options), held["all"]
            given = {str(name): list(value) for name, value in held["at"].items()}
            today = datetime.strptime(held["d"], "%Y-%m-%d").date()
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise unreadable from exc
        if not same:
            raise InvalidOptions(
                "This cursor belongs to a question with other options. Keep them the same, or "
                "start again without the cursor."
            )
        if order != [read.entry.id for read in reads]:
            raise InvalidOptions("The list of directories changed. Start again without the cursor.")
        for read in reads:
            read.state = State(begun=True, done=True)
            if read.entry.id in given:
                try:
                    read.state = State.unpacked(given[read.entry.id], self.reader(read.entry))
                except (ValueError, TypeError) as exc:
                    raise unreadable from exc
            read.question = replace(read.question, today=today)

    # One listing

    async def _one(self, listing_id: str) -> AdapterResult:
        name, _, key = listing_id.partition(":")
        entry = _entry(self._entries(), name)
        reader = self.reader(entry)
        # A web list on one page is read again and searched, like a file.
        listed = entry.item is None and entry.on_one_page
        table = entry.reader in TABLE_READERS or listed
        parts = tuple(unquote(part) for part in key.split("|"))
        if len(parts) != len(entry.key_column):
            names = " and ".join(column.source[0] for column in entry.key_column)
            raise InvalidOptions(f"An ID of {entry.id} holds {names}, joined with |")
        try:
            if listed:
                batch = await reader.read(entry, Question(), None, _MOST_ROWS)
                same = [held for held in batch.rows if key_id(entry, held[1]) == key]
                batch = replace(batch, rows=same)
            else:
                batch = await reader.one(entry, Question(key=parts))
        except ValidationError as exc:
            raise InvalidOptions(
                f"{entry.id} has no ID like this. A part of it is too long"
            ) from exc
        except UpstreamError as exc:
            if exc.upstream_status == 404 and not table:
                raise ResourceNotFound(f"{entry.name} has no company {key}") from exc
            raise
        if not batch.rows:
            raise ResourceNotFound(f"{entry.name} has no company {key}")
        rows = [row for _, row in batch.rows]
        rule = company_condition(entry) if table else None
        # A database has its own idea of equal: Active, ACTIVE and Active with blanks behind it.
        loose = table and entry.reader != "table_file"
        firms = [row for row in rows if rule is None or holds(rule, row, loose=loose)]
        if not firms:
            raise ResourceNotFound(f"{entry.name} marks {key} as a person, not a company")
        # The same key can stand on an ended and on a current row.
        current = table_parts(entry, Question(newest=batch.newest)).get("active")
        if listed and current is not None:
            current = _web_current(entry, Question())
        valid = [
            row for row in firms if current and holds(current, _shown(entry, row), loose=loose)
        ]
        row = (valid or firms)[0]
        columns = (entry.item.columns or None) if entry.item else None
        own = None if table or not columns else key
        built = build_listing(entry, row, reader, columns=columns, key=own)
        if isinstance(built, str):
            raise UpstreamError(f"{entry.name} sent a row with {_LEFT_OUT[built]}")
        listing = built.listing
        if is_person_name(str(listing["name"])):
            raise ResourceNotFound(f"{entry.name} has a person under {key}, not a company")
        if listing["id"] != listing_id:
            raise UpstreamError(f"{entry.name} answered with another company")
        data: dict[str, JsonValue] = {"listing": listing}
        if entry.bought:
            data["bought_data"] = _BOUGHT
        if table and current is not None:
            data["current"] = bool(valid)
        if built.personal_email:
            data["personal_emails_left_out"] = 1
        data |= {"directory": entry.name, "publisher": entry.publisher, "limits": entry.limits}
        return AdapterResult(
            data=data,
            source_urls=[batch.url],
            primitives=[_organization(listing, entry)],
            license=entry.license,
            attribution=entry.publisher,
        )


def _is_about_another(entry: Directory, place: Place | None) -> bool:
    """A list that is nearly all in one state has next to nothing for another one."""
    home = place.home if place else None
    return bool(home and entry.mostly and home not in entry.mostly)


def _reaches(entry: Directory) -> bool:
    return any(map(entry.holds, _CONTACTS)) and not entry.bought


def _shares(entries: Sequence[Directory], limit: int) -> list[int]:
    """How many rows to ask of each directory. A list with a phone or a website gets twice as many
    as one without, because a row that nobody can call helps less. Bought data gets one part."""
    parts = [1 + _reaches(entry) for entry in entries]
    whole = sum(parts) or 1
    shares = [limit * part // whole for part in parts]
    # Everyone gets a row, as long as there are enough, and the best lists get what is left.
    shares = [max(share, 1) for share in shares] if limit >= len(shares) else shares
    for index in range(len(shares)):
        shares[index] += sum(shares) < limit
    while shares and sum(shares) < limit:
        shares[0] += 1
    while sum(shares) > limit:
        shares[shares.index(max(shares))] -= 1
    return shares


def _can_fill(reads: Iterable[Read], limit: int) -> bool:
    """These directories have the rows for the whole answer, or go on to give them."""
    held = [read for read in reads if read.listings and not read.error]
    return sum(len(read.listings) for read in held) >= limit or any(
        not read.state.done and not read.left_out for read in held
    )


async def _until_enough(
    tasks: Mapping[asyncio.Task[None], Read], soon: float | None, limit: int
) -> None:
    """Wait for every directory. After ``soon`` stop the slow ones, once another one gave rows.
    Stop them earlier when the others can fill the answer."""
    pending = set(tasks)
    early = soon - _SOON_SECONDS + _ENOUGH_SECONDS if soon is not None else 0.0
    while pending:
        left = None
        if soon is not None:
            now = time.monotonic()
            if early < soon and _can_fill((tasks[t] for t in tasks if t not in pending), limit):
                soon = early
            left = max(0.0, soon - now)
            if left == 0 and any(read.listings for read in tasks.values()):
                for task in pending:
                    clock = tasks[task].clock
                    if clock is not None and not clock.expired():
                        clock.reschedule(asyncio.get_running_loop().time())
                soon = left = None
            elif left == 0:
                left = 1.0  # a directory of many pages can get its first row in between
        done, pending = await asyncio.wait(
            pending, timeout=left, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()


def _entry(entries: Mapping[str, Directory], name: str) -> Directory:
    if name in entries:
        return entries[name]
    near = get_close_matches(name, entries, n=3, cutoff=0.5)
    hint = f" Close IDs: {', '.join(near)}." if near else ""
    raise InvalidOptions(f"No directory has the ID {name!r}. Use directories.find.{hint}")


def _why_not(entry: Directory, place: Place | None, needs: Sequence[str]) -> str | None:
    """Why a directory cannot answer, so an empty answer is never taken for none."""
    for need in needs:
        if entry.holds(need):
            continue
        if entry.holds_on_page(need):
            return f"It gives {need} only on the page of one company. Use listings.get for that."
        return f"It does not give {need}."
    if place is None:
        return None
    if place.country and not {place.country, "WORLD"} & {*entry.country}:
        return f"It covers {', '.join(entry.country)}, not {place.text}."
    fields = {"city": "address.city", "postal_code": "address.postal_code", "county": "county"}
    for part, name in fields.items():
        known = entry.filter_column(part) or name in entry.columns or part in entry.pages.filters
        there = part == "city" and entry.in_city(place)
        there = there or (part == "county" and entry.in_county(place))
        if getattr(place, part) and not known and not there:
            if part == "city" and entry.cities:
                return f"It covers {', '.join(entry.cities)}, not {place.text}."
            return f"It does not give the {part.replace('_', ' ')} of a company."
    if place.region and place.region not in entry.regions:
        known = "address.region" in entry.columns or "region" in entry.pages.filters
        if not known and "region" not in entry.pages.each:
            if entry.regions:
                return f"It covers {', '.join(entry.regions)}, not {place.text}."
            return "It does not give the state of a company."
    if place.country and not place.region and entry.country != (place.country,):
        held = {"address.country", "address.region"} & {*entry.columns}
        if not held and "country" not in entry.pages.filters:
            return "It does not give the country of a company."
    return None


def _towns(entry: Directory) -> list[str]:
    """The towns or counties that a list is about, with their state."""
    return [f"{text}, {entry.regions[0]}" for text in entry.around]


def _too_far(entries: Iterable[Directory], asked: Asked, place: Place | None) -> list[str]:
    """Lists of this trade in the same state that are about towns too far away."""
    if place is None or not (place.city or place.county or place.postal_code):
        return []
    return [
        entry.id
        for entry in entries
        if entry.around
        and place.covered_by(entry.country, entry.regions)
        and entry.nearness(place) == "far"
        and matched_industries(entry, asked)[0] > 2
    ]


def _wider(entry: Directory, asked: Asked) -> list[str]:
    """The trades of a directory that hold the one asked for and others too."""
    trades = matched_industries(entry, asked)[1].items()
    return [trade.label for code, trade in trades if is_wider(code, trade.words, asked)]


def _is_wide_answer(entry: Directory, asked: Asked) -> bool:
    trades = matched_industries(entry, asked)[1].items()
    return any(
        is_wider(code, trade.words, asked) and not is_group_of_another(trade.words, asked)
        for code, trade in trades
    )


def _trade_names(entry: Directory, asked: Asked) -> list[str]:
    return [trade.label for trade in matched_industries(entry, asked)[1].values()]


def _ranked(
    entries: Iterable[Directory], asked: Asked, place: Place | None, needs: Sequence[str]
) -> list[tuple[int, Directory]]:
    """Directories of this trade and place, best first, with how well the trade fits."""
    held: list[tuple[tuple[Any, ...], int, Directory]] = []
    for entry in entries:
        score, _ = matched_industries(entry, asked)
        if score and (place is None or entry.covers(place)):
            held.append((_order(entry, score, place, needs), score, entry))
    return [(score, entry) for _, score, entry in sorted(held, key=lambda item: item[0])]


def _order(
    entry: Directory, score: int, place: Place | None, needs: Sequence[str]
) -> tuple[int, bool, int, int, bool, bool, int, bool, int, str]:
    """Best first: the trade, registers before bought data, the facts asked for, the place, a list
    kept for a few trades, ways to reach a company and size. A list of every business of a town has
    more wrong trades."""
    missing = sum(not entry.holds(need) for need in needs)
    contacts = sum(entry.holds(fact) for fact in _CONTACTS)
    away = _distance(entry, place)
    broad = len(entry.industries) > _MANY_TRADES
    # A data company guesses the trade, so the same words prove less there than in a register.
    sure = score - entry.bought
    # A list of 300 firms in the whole country has five or six in the state that was asked for.
    whole_country = not (entry.regions or entry.mostly) and "region" not in entry.pages.each
    few = bool(place and place.home and whole_country and (entry.counted or _FEW_ROWS) < _FEW_ROWS)
    # Next to a list of just this trade, a mixed one is often a copy of it.
    mixed = len(entry.industries) > _FEW_TRADES
    size = -(entry.counted or 0)
    return (-sure, entry.bought, missing, away, broad, few, -contacts, mixed, size, entry.id)


def _distance(entry: Directory, place: Place | None) -> int:
    """0 for a directory of just the place asked for, and more the less they have in common."""
    if place is None or not (place.city or place.home):
        # One list for the whole country says more than the list of one state.
        return 2 if entry.around else 1 if entry.regions else 0
    if entry.around:
        # A list of Los Angeles holds a part of California only.
        return {"inside": 0, "near": 2}.get(entry.nearness(place), 3)
    if entry.mostly:
        return 3 if _is_about_another(entry, place) else 1
    return 1 if entry.regions else 2


def _raise_all(failed: Sequence[Read], closest: dict[str, JsonValue] | None) -> None:
    errors = [cast(PergamonError, read.error) for read in failed]
    if len(failed) == 1:
        [error] = errors
        if closest and isinstance(error, UpstreamError) and error.details is None:
            error.message = f"{error.message.rstrip('.')}. {_told(closest)}"
            error.args, error.details = (error.message,), closest
        raise error
    raise UpstreamError(
        "None of the directories could be read, so this is not evidence that no company fits"
        + (f". {_told(closest)}" if closest else ""),
        details=[
            {"directory": read.entry.id, "error": error.message}
            for read, error in zip(failed, errors, strict=True)
        ],
    )


# Sources that take any trade in words. They say less than a list of the trade.
_ANY_TRADE = (
    (
        *("yellowpages", "businesses.search"),
        "Yellow Pages. Listings can be old",
        {"query": "{trade}", "location": "{town}"},
    ),
    (
        *("bbb", "businesses.search"),
        "Better Business Bureau. Listings can be old",
        {"query": "{trade}", "location": "{town}"},
    ),
    (
        *("sba-loans", "ppp_loans.search"),
        "Firms with a PPP loan of $150,000 or more in 2020 or 2021, with their employee counts",
        {"industry": "{trade}", "state": "{state}", "city": "{city}"},
    ),
)


def any_trade_sources(asked: Asked, place: Place | None) -> list[JsonValue]:
    """General sources with the call filled in. All of them cover the US only."""
    if place is None or place.country != "US" or asked.by_code or not place.home:
        return []
    town = place.text if place.city or place.postal_code else None
    known = {"trade": asked.text, "town": town, "state": place.home, "city": place.city}
    found: list[JsonValue] = []
    for provider, capability, name, wanted in _ANY_TRADE:
        filled = {key: known[slot.strip("{}")] for key, slot in wanted.items()}
        if any(filled[key] is None for key in filled if key != "city"):
            continue
        options: dict[str, JsonValue] = {key: text for key, text in filled.items() if text}
        call: JsonValue = {"provider": provider, "capability": capability, "options": options}
        found.append({"id": provider, "name": name, "next": call})
    return found


def _nearest(
    entries: Iterable[Directory],
    asked: Asked,
    place: Place | None,
    needs: Sequence[str],
    near: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    """The most useful things to try when no list answers. Nobody is contacted."""
    away = [
        entry
        for score, entry in _ranked(entries, asked, None, needs)
        if score > 2 and place and not entry.covers(place) and not _wider(entry, asked)
    ]
    home = [entry for entry in away if place and place.country in (None, *entry.country)]
    home.sort(key=lambda entry: -(entry.counted or 0))
    unread = sorted(
        ((known, score) for known, score in _unread(asked, place) if score > 2),
        key=lambda item: (-item[1], item[0].seen != "opened", item[0].name),
    )
    data: dict[str, JsonValue] = {
        "other_sources": [
            _source(source, place, needs)
            for _, source in _served(asked, place, needs)[:_MOST_ADDING]
        ],
        "related_directories": dict(list(near.items())[:_MOST_ADDING]),
        "same_trade_elsewhere": [
            {
                "id": entry.id,
                "name": entry.name,
                "covers": cast(JsonValue, _towns(entry) or list(entry.regions or entry.country)),
            }
            for entry in home[:_MOST_ADDING]
        ],
        "countries_with_this_trade": cast(
            JsonValue,
            sorted({code for entry in away for code in entry.country}) if not home else [],
        ),
        "known_but_not_read": [_known(known) for known, _ in unread[:_MOST_ADDING]],
        "any_trade": any_trade_sources(asked, place),
    }
    return {name: value for name, value in data.items() if value}


def _told(closest: Mapping[str, JsonValue]) -> str:
    """The same in a few sentences, because some clients show only the text of an error."""

    def ids(name: str, key: str = "id") -> str:
        rows = cast(list[dict[str, JsonValue]], closest.get(name) or [])
        return ", ".join(str(row[key]) for row in rows)

    told = []
    if "other_sources" in closest:
        told.append(f"Other Pergamon sources do: {ids('other_sources')}.")
    if near := cast(dict[str, list[str]], closest.get("related_directories") or {}):
        named = [f"{name} ({', '.join(trades)})" for name, trades in near.items()]
        told.append(
            f"These list a nearby trade: {'; '.join(named)}. Name one in directories to read it."
        )
    if rows := cast(list[dict[str, Any]], closest.get("same_trade_elsewhere") or []):
        named = [f"{row['id']} ({'; '.join(row['covers'][:3])})" for row in rows]
        told.append(f"Lists of this trade in other places: {', '.join(named)}.")
    elif countries := closest.get("countries_with_this_trade"):
        told.append(
            f"Lists of this trade cover {', '.join(cast(list[str], countries))} so far, not this "
            "country."
        )
    if "known_but_not_read" in closest:
        told.append(
            f"Known lists that are not read here: {ids('known_but_not_read', 'url')}. Open them."
        )
    if "any_trade" in closest:
        told.append(f"These take any trade: {ids('any_trade')}.")
    if not told:
        return "Pergamon knows no list of this trade. Try other words for it."
    return " ".join(told) + " details or closest holds each call."


def _served(asked: Asked, place: Place | None, needs: Sequence[str]) -> list[tuple[int, Elsewhere]]:
    """Other Pergamon sources of this trade and place, best first."""
    held = []
    for source in elsewhere():
        score = max((closeness(asked, [c], w) for c, w in source.industries.items()), default=0)
        if score > 1 and _serves(source, place):
            missing = sum(need not in source.has for need in needs)
            contacts = sum(fact in source.has for fact in _CONTACTS)
            held.append(((-score, missing, -contacts, source.id), score, source))
    return [(score, source) for _, score, source in sorted(held, key=lambda item: item[0])]


def _unread(asked: Asked, place: Place | None) -> list[tuple[CatalogEntry, int]]:
    """Lists that somebody found and no reader reads yet."""
    return [
        (known, closeness(asked, known.naics, known.words))
        for known in catalog()
        if known.status in _OPEN
        and (place is None or place.covered_by(known.country, known.regions))
    ]


def _would_add(spare: Sequence[Directory]) -> dict[str, list[str]]:
    """The directories that fit, were not read and give a way to reach a company."""
    held = {fact: [entry.id for entry in spare if entry.holds(fact)] for fact in _CONTACTS}
    return {fact: names[:_MOST_ADDING] for fact, names in held.items() if names}


def _contact_notes(
    reads: Sequence[Read], spare: Sequence[Directory], listings: Sequence[Listing]
) -> list[str]:
    """Which contact facts most rows lack, and which other directory gives them."""
    notes = []
    more = _would_add(spare)
    for fact in _CONTACTS:
        without = sum(not listing.get(fact) for listing in listings)
        if without * 2 <= len(listings):
            continue
        told = f"{without} of {len(listings)} rows have no {fact}."
        if fact in more:
            told += f" These directories give one and were not read: {', '.join(more[fact])}."
        elif not any(read.entry.holds(fact) for read in reads):
            page = [r.entry.id for r in reads if r.listings and r.entry.holds_on_page(fact)]
            told += (
                f" listings.get gives it for one company of {', '.join(page)}."
                if page
                else f" None of the directories that were read gives a {fact}."
            )
        notes.append(told)
    return notes


def _old_name_notes(reads: Sequence[Read], needs: Iterable[str]) -> list[str]:
    """Where a fact was asked for by its older name, and which lists have it under a new one."""
    held = {
        read.entry.id: {name.removeprefix("size.") for name in read.entry.facts["rows"]}
        for read in reads
        if read.reads
    }
    notes = []
    for need in map(fact_name, needs):
        if need in _OLD_NEEDS:
            old, (new, why) = need, _OLD_NEEDS[need]
            lists, now = [name for name, facts in held.items() if new in facts], f"facts.{new}"
        elif (old := need.removeprefix("size.")) in _OLD_SIZES:
            new, why = _OLD_SIZES[old]
            # Another list can have a count of its own under this name.
            lists = [name for name, facts in held.items() if old in _old_sizes(facts)]
            now = f"size.{new}"
        else:
            continue
        if lists:
            notes.append(f"In {', '.join(lists)}, {old} was checked on {now}. {why}")
    return list(dict.fromkeys(notes))


def _notes(
    reads: Sequence[Read],
    spare: Sequence[Directory],
    unfit: Mapping[str, str],
    near: Mapping[str, JsonValue],
    listings: Sequence[Listing],
    cursor: str | None,
) -> list[str]:
    notes = []
    if failed := [read.entry.id for read in reads if read.error]:
        notes.append(
            f"Could not read {', '.join(failed)}. This is not the full list. See the error in "
            "directories. The cursor asks again."
        )
    if unfit or any(read.skipped for read in reads):
        notes.append("A directory cannot answer this question and was not read.")
    if cursor:
        notes.append("There may be more. Pass next_cursor with the same options.")
    if spare:
        notes.append(
            f"One call reads {_MOST_DIRECTORIES} directories at most. {len(spare)} more fit and "
            "were not read. See other_directories, best first, and name them in directories."
        )
        if any(_is_about_another(entry, reads[0].question.place) for entry in spare):
            notes[-1] += " The last ones are mainly about another state."
    notes += _contact_notes(reads, spare, listings)
    if near:
        notes.append(
            "related_directories list a wider or a nearby trade and were not read. Name one in "
            "directories to read it."
        )
    if any(read.wider and read.listings for read in reads):
        notes.append("Some rows come from a list of a wider trade. See wider_trade.")
    place = reads[0].question.place
    if place and place.city and place.region is None and listings:
        found = {str(cast(dict[str, str], x.get("address") or {}).get("region")) for x in listings}
        if place.country is None or len(found) > 1:
            notes.append(f"{place.city} can be in more than one state. Add the state or country.")
    if pages := sum(bool(listing.get("web_page")) for listing in listings):
        notes.append(
            f"{pages} rows have web_page: a page on a social network, a review site, a marketplace "
            "or the publisher's own site. It can be the only page of the company. It is not in "
            "website, because it does not show that the company has a site of its own."
        )
    if uncounted := [read.entry.id for read in reads if read.uncounted]:
        notes.append(
            f"{', '.join(uncounted)} did not count its rows, so how many fit is unknown. The rows "
            "shown were read well."
        )
    wanted = ", ".join(reads[0].question.needs)
    if lacking := sum(read.left_out["missing_needed_fact"] for read in reads):
        fits = "row fits otherwise and lacks" if lacking == 1 else "rows fit otherwise and lack"
        notes.append(
            f"{lacking} {fits} a fact you asked for ({wanted}). Leave needs out to see such rows."
            + (
                " A page on another site is not counted as a website. It is in web_page."
                if "website" in wanted
                else ""
            )
        )
    elif wanted and not listings and not cursor:
        notes.append(f"A company without {wanted} was not looked for. Leave needs out to see it.")
    if unplaced := sum(read.left_out["no_place"] for read in reads):
        notes.append(
            f"{unplaced} rows were left out because they give no place to check. Such a company "
            "can still be in the place you asked for."
        )
    if not listings and cursor:
        notes.append(
            "No row on this page fits, and there is more to read. This is not evidence that no "
            "such company is listed."
        )
    if not listings and not cursor:
        notes.append(
            "No row fits. That does not prove that no such company exists. Try other words or a "
            "wider place."
        )
    if rough := sum(bool(listing.get("bought_data")) for listing in listings):
        notes.append(
            f"{rough} of {len(listings)} rows are from bought data and have bought_data: true. "
            "The trade is a guess there. Check it by the name or the website."
        )
    if any(listing.get("possible_matches") for listing in listings):
        notes.append(
            "possible_matches names rows that may be the same company. They stand side by side, "
            "the fullest first. Check them before you count companies."
        )
    if added := sum(bool(listing.get("from_other_lists")) for listing in listings):
        notes.append(
            f"{added} rows have from_other_lists: a phone, website, email or address that only "
            "another list gives for the same name with the same phone, street or website. Cite the "
            "listing named there for it."
        )
    return notes


def _joined(texts: Iterable[str | None]) -> str | None:
    return "; ".join(dict.fromkeys(text for text in texts if text)) or None


_NOT_IN_ATTRIBUTES = frozenset(
    ("id", "name", "website", "source_url", "industries", "row_updated_at")
)


def _organization(listing: Listing, entry: Directory) -> Organization:
    address = cast(dict[str, str], listing.get("address") or {})
    held = cast(dict[str, str], listing.get("license") or {})
    trades = cast(list[dict[str, str]], listing.get("industries") or [])
    name = str(listing["name"])
    parts = (address.get(part) for part in ("street", "city", "region", "postal_code", "country"))
    location = ", ".join(part for part in parts if part)
    kept = {key: value for key, value in listing.items() if key not in _NOT_IN_ATTRIBUTES}
    if older := _old_sizes(cast(dict[str, JsonValue], listing.get("size") or {})):
        # A short record leaves these names out.
        kept["older_sizes"] = cast(JsonValue, older)
    said = {"directory_name": entry.name, "publisher": entry.publisher, "homepage": entry.homepage}
    return Organization(
        id=primitive_id(PROVIDER, str(listing["id"])),
        provider=PROVIDER,
        title=name,
        name=name,
        url=str(listing["source_url"]),
        website=cast(str | None, listing.get("website")),
        identifiers={
            "listing_id": str(listing["id"]),
            **({"license_number": held["number"]} if held.get("number") else {}),
        },
        industry=trades[0]["words"] if trades else None,
        location=location or None,
        updated_at=parse_datetime(listing.get("row_updated_at")),
        attributes={**said, **kept},
    )


# The cursor


def _fingerprint(options: SearchOptions) -> str:
    asked = options.model_dump(mode="json", exclude={"cursor", "limit"})
    return hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()[:16]


def _pack(options: SearchOptions, reads: Sequence[Read]) -> str:
    state = {
        "v": 1,
        "q": _fingerprint(options),
        # The day decides which rows are current, so a cursor keeps the day it started on.
        "d": reads[0].question.today.isoformat(),
        "at": {read.entry.id: read.state.packed() for read in reads if not read.state.done},
        "all": [read.entry.id for read in reads],
    }
    return base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode()).decode()


# ------------------------------------------------------------------------------------- find


def find(entries: Mapping[str, Directory], options: FindOptions) -> AdapterResult:
    """Directories that fit, readable ones first. Everything comes from local files."""
    asked = asked_industry(options.industry) if options.industry else None
    place = parse_place(options.place) if options.place else None
    needs = _asked_facts(options.needs)
    words = (options.query or "").casefold().split()

    def named(*texts: str) -> bool:
        whole = " ".join(texts).casefold()
        return all(word in whole for word in words)

    found: list[tuple[tuple[Any, ...], dict[str, JsonValue]]] = []
    readable: list[Directory] = []
    if options.status in (None, "readable"):
        for entry in entries.values():
            score, trades = matched_industries(entry, asked) if asked else (5, entry.industries)
            covered = place is None or entry.covers(place)
            kind = options.kind in (None, entry.kind)
            if score and covered and kind and named(entry.name, entry.publisher, entry.id):
                order = (0, *_order(entry, score, place, needs))
                readable.append(entry)
                found.append((order, _readable(entry, trades, options, needs) | _loose(score)))
    if options.status in (None, "elsewhere"):
        for source in elsewhere():
            codes = source.industries.items()
            score = max((closeness(asked, [c], w) for c, w in codes), default=0) if asked else 5
            kind = options.kind in (None, source.kind)
            if score and kind and _serves(source, place) and named(source.name, source.provider):
                missing = sum(need not in source.has for need in needs)
                row = _source(source, place, needs) | _loose(score)
                found.append(((1, -score, missing, source.id), row))
    if options.status not in ("readable", "elsewhere"):
        for known in catalog():
            score = closeness(asked, known.naics, known.words) if asked else 5
            covered = place is None or place.covered_by(known.country, known.regions)
            right = options.kind in (None, known.kind) and options.status in (None, known.status)
            if score and covered and right and named(known.name, known.publisher):
                missing = sum(need not in map(fact_name, known.has) for need in needs)
                unseen = known.seen != "opened"
                row = _known(known) | _loose(score)
                found.append(((2, -score, unseen, missing, known.name), row))
    found.sort(key=lambda item: item[0])
    shown = [row for _, row in found[options.offset : options.offset + options.limit]]
    end = options.offset + len(shown)
    groups = Counter(order[0] for order, _ in found)
    unopened = sum(row.get("opened") is False for _, row in found)
    data: dict[str, JsonValue] = {"directories": cast(JsonValue, shown), "count": len(shown)}
    if asked:
        data["industry"] = {"asked": asked.text, "naics": list(asked.codes)}
    data["totals"] = {
        "readable": groups[0],
        "in_another_source": groups[1],
        "known_but_not_read": groups[2],
        "never_opened": unopened,
    }
    notes = []
    if unopened:
        notes.append(
            f"{unopened} of these were only seen in a search result. Nobody opened them, so their "
            "content is not checked. They have opened: false."
        )
    if groups[2]:
        notes.append("Pergamon does not read directories without a next call. Open their url.")
    if not found:
        notes.append("No known directory fits. That does not prove that none exists.")
    if asked and place and not options.query and not readable and options.status is None:
        near: dict[str, JsonValue] = {}
        if closest := _nearest(entries.values(), asked, place, needs, near):
            data["closest"] = closest
            notes.append(f"No list that Pergamon reads fits. {_told(closest)}")
    if place and place.country is None:
        notes.append("Add a state or country to the city to leave out other places.")
    if notes:
        data["notes"] = cast(JsonValue, notes)
    urls = [str(row["homepage"]) for row in shown if row["status"] == "readable"]
    more = end < len(found)
    return AdapterResult(
        data=data,
        source_urls=urls,
        page=Page(next_cursor=str(end) if more else None, total=len(found)),
        primitives=[_dataset(row) for row in shown],
    )


_FIT = {
    1: "It lists a wider or a nearby trade.",
    2: "Only a part of the words fits. Check that this is the trade you asked for.",
}


_MIXED = "The publisher keeps several trades in one group. Check that a company is in this trade."


def _loose(score: int) -> dict[str, JsonValue]:
    return {"fit": _FIT[score]} if score in _FIT else {}


def _serves(source: Elsewhere, place: Place | None) -> bool:
    if place is None:
        return True
    pairs = [code.partition("-") for code in source.places]
    countries = {country for country, _, _ in pairs}
    regions = [region for _, _, region in pairs if region]
    return place.covered_by(countries, regions)


def _readable(
    entry: Directory,
    trades: Mapping[str, Any],
    options: FindOptions,
    needs: Sequence[str],
) -> dict[str, JsonValue]:
    search: dict[str, JsonValue] = {"directories": [entry.id]}
    if options.industry and trades:
        search["industry"] = options.industry
    if options.place:
        search["place"] = options.place
    if held := [need for need in needs if entry.holds(need)]:
        search["needs"] = cast(JsonValue, held)
    row: dict[str, JsonValue] = {
        "status": "readable",
        "id": entry.id,
        "name": entry.name,
        "publisher": entry.publisher,
        "homepage": entry.homepage,
        "kind": entry.kind,
        "covers": cast(JsonValue, list(entry.regions or entry.country)),
        "covers_only": cast(JsonValue, _towns(entry)),
        "trades": cast(JsonValue, {code: trade.label for code, trade in trades.items()}),
        "has": cast(JsonValue, list(entry.facts["rows"])),
        "only_on_the_page_of_one_company": cast(JsonValue, list(entry.facts["one_company"])),
        "does_not_have": cast(JsonValue, entry.lacks()),
        "rows": entry.counted,
        "counted_on": entry.counted_on.isoformat() if entry.counted_on else None,
        "bought_data": _BOUGHT if entry.bought else None,
        "limits": entry.limits,
        "next": {"provider": PROVIDER, "capability": "listings.search", "options": search},
    }
    return {name: value for name, value in row.items() if value not in (None, [], {})}


def filled_options(
    source: Elsewhere, place: Place | None, query: str | None = None
) -> tuple[dict[str, JsonValue], list[str]]:
    """Options with the place filled in, and what the caller still has to add."""
    known = {
        "state": place.region if place else None,
        "city": place.city if place else None,
        "postal_code": place.postal_code if place else None,
        "query": query,
    }
    out: dict[str, JsonValue] = {}
    for name, value in source.options.items():
        slots = re.findall(r"\{([a-z_]+)\}", value) if isinstance(value, str) else []
        if any(known.get(slot) is None for slot in slots):
            continue
        for slot in slots:
            value = str(value).replace(f"{{{slot}}}", str(known[slot]))
        out[name] = value
    return out, [name for name in source.must_have if known.get(name) is None]


def _source(source: Elsewhere, place: Place | None, needs: Sequence[str]) -> dict[str, JsonValue]:
    options, missing = filled_options(source, place)
    row: dict[str, JsonValue] = {
        "status": "elsewhere",
        "id": source.id,
        "name": source.name,
        "kind": source.kind,
        "covers": cast(JsonValue, list(source.places)),
        "has": cast(JsonValue, list(source.has)),
        "next": {
            "provider": source.provider,
            "capability": source.capability,
            "options": cast(JsonValue, options),
        },
    }
    if missing:
        row["add_first"] = cast(JsonValue, missing)
    return row


def _known(entry: CatalogEntry) -> dict[str, JsonValue]:
    opened = entry.seen == "opened"
    row: dict[str, JsonValue] = {
        "status": entry.status,
        "name": entry.name,
        "publisher": entry.publisher,
        "url": entry.url,
        "kind": entry.kind,
        "covers": cast(JsonValue, list(entry.regions or entry.country)),
        "trades": cast(JsonValue, list(entry.words[:5])),
        "has": cast(JsonValue, list(entry.has)),
        "size": entry.size,
        "why_not_read": entry.why,
        "opened": opened,
        "checked": None if opened else "Only seen in a search result. Never opened.",
    }
    return {name: value for name, value in row.items() if value not in (None, [], {})}


def _dataset(row: Mapping[str, JsonValue]) -> Dataset:
    name = str(row["name"])
    url = row.get("homepage") or row.get("url")
    following = cast(dict[str, JsonValue], row.get("next") or {})
    key = str(row.get("id") or urlsplit(str(url)).netloc + urlsplit(str(url)).path)
    return Dataset(
        id=primitive_id(PROVIDER, "directory", key),
        provider=PROVIDER,
        title=name,
        name=name,
        url=str(url) if url else None,
        publisher=str(row.get("publisher") or following.get("provider") or "") or None,
        identifiers={"directory": str(row["id"])} if row.get("id") else {},
        labels=[str(row["status"]), str(row["kind"])],
        attributes={
            key: value for key, value in row.items() if key not in ("name", "publisher", "id")
        },
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [IndustryDirectoriesAdapter(settings, http)]
