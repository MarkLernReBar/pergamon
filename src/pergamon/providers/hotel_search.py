"""Look one hotel up by name, place, phone or owner, and join what each source says about it.

A chain's hotel list gives the brand and sometimes the rooms and an operator's email domain.
Florida's lodging licences give the rooms and the licence holder of every hotel, also of an
independent one. The hotel tax permits of Texas give the company that files the tax for every hotel
and the day it started, and no rooms. A register and a chain are joined on the street number and
ZIP code, or on the phone.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.errors import InvalidOptions
from pergamon.prospect_identity import phone
from pergamon.providers.florida_lodging import RANKS, LodgingLicense
from pergamon.providers.rental_managers import _kind as _name_kind
from pergamon.providers.texas_hotels import HotelPermit, is_new
from pergamon.providers.utils import site_fields

FLORIDA = "Florida lodging licence"
# States with a public file that gives the rooms of every licensed hotel.
ROOM_REGISTERS = {"FL": FLORIDA}
TEXAS = "Texas hotel tax permit"
MAP = "OpenStreetMap"
# States with a public file that names the company behind every hotel.
OWNER_REGISTERS = {"FL": FLORIDA, "TX": TEXAS}

# Words that say little about which hotel is meant.
_LOOSE = frozenset("a an and at by collection hotel hotels in inn motel of resort the".split())
_SAME = {"st": "saint", "mt": "mount", "ft": "fort", "intl": "international", "&": "and"}


class HotelSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=150,
        description=(
            "Hotel name or part of it, with or without its brand and city, such as Courtyard "
            "Tucson Airport. Every word must be in the published name, brand or city."
        ),
    )
    city: str | None = Field(default=None, min_length=2, max_length=60, description="City name.")
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="US state such as Florida or FL."
    )
    zip_code: str | None = Field(
        default=None, pattern=r"^\d{5}$", description="Five-digit ZIP code of the hotel."
    )
    address: str | None = Field(
        default=None,
        min_length=3,
        max_length=150,
        description="Street address with its number. Use it with city, state or zip_code.",
    )
    phone: str | None = Field(
        default=None, min_length=10, max_length=30, description="Phone number of the hotel."
    )
    brand: str | None = Field(
        default=None, min_length=2, max_length=60, description="Brand such as Courtyard."
    )
    owner: str | None = Field(
        default=None,
        min_length=3,
        max_length=150,
        description=(
            "Words of the company that holds the Florida lodging licence or files the Texas hotel "
            "tax. Florida and Texas only."
        ),
    )
    permit_from: date | None = Field(
        default=None,
        description=(
            "Texas only. Hotels whose tax permit starts on this day or later, which shows new "
            "hotels, hotels that open in the coming months and hotels with a new owner."
        ),
    )
    permit_to: date | None = Field(
        default=None, description="Texas only. Hotels whose tax permit starts by this day."
    )
    new_hotels_only: bool = Field(
        default=False,
        description=(
            "Texas only. Leave out hotels with an earlier permit at the same address, which "
            "changed hands and are not new."
        ),
    )
    min_rooms: int | None = Field(
        default=None, ge=1, le=20_000, description="Fewest rooms. Hotels without a count drop out."
    )
    max_rooms: int | None = Field(
        default=None, ge=1, le=20_000, description="Most rooms. Hotels without a count drop out."
    )
    limit: int = Field(default=20, ge=1, le=200, description="How many hotels to return.")
    offset: int = Field(default=0, ge=0, le=20_000, description="How many hotels to skip.")

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = US_STATES.get(value.casefold(), value.upper()) if value else None
        if code is not None and code not in US_STATES.values():
            raise ValueError("Use a US state such as Florida or FL")
        return code

    @field_validator("phone")
    @classmethod
    def _ten_digits(cls, value: str | None) -> str | None:
        if value is not None and not phone_digits(value):
            raise ValueError("Use a US phone number with ten digits")
        return value

    @model_validator(mode="after")
    def _enough(self) -> HotelSearch:
        if not any(
            (self.name, self.city, self.state, self.zip_code, self.phone, self.brand, self.owner)
        ):
            raise ValueError("Use at least a name, city, state, zip_code, phone, brand or owner")
        if self.address and not re.match(r"\d", self.address):
            raise ValueError("Start the address with its street number")
        if self.address and not (self.city or self.state or self.zip_code):
            raise ValueError("Use address with a city, state or zip_code")
        if self.min_rooms and self.max_rooms and self.min_rooms > self.max_rooms:
            raise ValueError("The minimum is above the maximum")
        if self.owner and not words(self.owner):
            raise ValueError("Use the name of one company")
        if self.by_permit and self.state != "TX":
            raise ValueError("permit_from, permit_to and new_hotels_only need the state TX")
        if self.permit_from and self.permit_to and self.permit_from > self.permit_to:
            raise ValueError("permit_from is after permit_to")
        return self

    @property
    def by_permit(self) -> bool:
        return bool(self.permit_from or self.permit_to or self.new_hotels_only)

    @property
    def one_hotel(self) -> bool:
        return bool(self.name or self.phone or self.address)


@dataclass(slots=True)
class Listing:
    """One hotel in one source."""

    source: str
    source_url: str
    as_of: str | None
    name: str
    street: str
    city: str
    state: str
    zip: str
    phone: str
    rooms: int | None = None
    brand: str = ""
    chain: str = ""
    brand_from: str = "the chain's hotel list"
    kind: str = "hotel"
    operator_domain: str = ""
    website: str = ""
    licence: LodgingLicense | None = None
    permit: HotelPermit | None = None
    # The company on the licence or behind the permit, and where it has its office.
    holder: str = ""
    holder_place: str = ""

    @property
    def registered(self) -> bool:
        return self.licence is not None or self.permit is not None


def phone_digits(text: str) -> str:
    digits = phone(text) or ""
    return digits if len(digits) == 10 else ""


@lru_cache(maxsize=100_000)
def words(text: str) -> frozenset[str]:
    """The telling words of a name. St. Regis and Saint Regis read the same."""
    plain = re.sub(r"['\u2019.®™]", "", text.casefold())
    found = [_SAME.get(word, word) for word in re.findall(r"[^\W_]+", plain)]
    return frozenset(word for word in found if word not in _LOOSE)


def _door(street: str, code: str) -> str:
    """The street number and the ZIP code, which two sources write the same way."""
    number = re.match(r"\s*(\d+)", street)
    return f"{number[1]} {code[:5]}" if number and re.match(r"\d{5}", code) else ""


def _street_words(street: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]{3,}", street.casefold()) if word.isalpha()}


def _same_street(one: str, other: str) -> bool:
    """FM 1092 RD is FM 1092 Road, I-35N is North IH-35 and Legend Lake Pkwy is LEGENDLAKE."""
    if _street_words(one) & _street_words(other):
        return True
    (road, plain), (road_too, plain_too) = (
        (set(re.findall(r"\d+", rest)), re.sub(r"[^a-z]", "", rest.casefold()))
        for rest in (re.sub(r"^\s*\d+", "", street) for street in (one, other))
    )
    return bool(road & road_too) or any(
        len(word) > 7 and word in text
        for words_of, text in ((one, plain_too), (other, plain))
        for word in _street_words(words_of)
    )


def _same_hotel(one: Listing, other: Listing) -> bool:
    if one.phone and one.phone == other.phone and one.zip[:5] == other.zip[:5]:
        return True
    door = _door(one.street, one.zip)
    if not door or door != _door(other.street, other.zip):
        return False
    return _same_street(one.street, other.street)


def florida_listing(lodging: LodgingLicense, as_of: str | None) -> Listing:
    home = lodging.homes[0]
    return Listing(
        source=FLORIDA,
        source_url=lodging.url,
        as_of=as_of,
        name=lodging.trading_name or lodging.holder,
        street=home.street,
        city=home.city.title(),
        state="FL",
        zip=home.zip[:5],
        phone=phone_digits(lodging.site_phone) or phone_digits(lodging.phone),
        rooms=lodging.units,
        kind=RANKS[lodging.rank],
        licence=lodging,
        holder=lodging.holder
        if _name_kind(lodging.holder) == "company"
        else "a name that is or may be a private person",
    )


def texas_listing(permit: HotelPermit, as_of: str, url: str) -> Listing:
    return Listing(
        source=TEXAS,
        source_url=url,
        as_of=as_of,
        name=permit.name,
        street=permit.street,
        city=permit.city.title(),
        state="TX",
        zip=permit.zip,
        phone="",
        kind=permit.kind,
        permit=permit,
    )


def join(listings: Iterable[Listing]) -> list[list[Listing]]:
    """Listings of one hotel together. Two licences or two chain rows never become one hotel."""
    chains: list[list[Listing]] = []
    nearby: defaultdict[str, list[list[Listing]]] = defaultdict(list)
    licences = []
    mapped = []
    for listing in listings:
        if listing.source == MAP:
            mapped.append(listing)
            continue
        if listing.registered:
            licences.append(listing)
            continue
        group = [listing]
        chains.append(group)
        nearby[listing.zip[:5]].append(group)
    for listing in licences:
        fits = [
            group
            for group in nearby.get(listing.zip[:5], [])
            if len(group) == 1 and _same_hotel(group[0], listing)
        ]
        # Two brands can share one building, and then the licence belongs to either.
        named = [g for g in fits if words(g[0].brand) & words(listing.name)]
        chosen = named if len(named) == 1 else fits
        if len(chosen) == 1:
            chosen[0].append(listing)
        else:
            chains.append([listing])
    for listing in mapped:
        same = [group for group in chains if any(_same_hotel(one, listing) for one in group)]
        if same:
            # The map can hold every building of one hotel.
            if all(one.source != MAP for one in same[0]):
                same[0].append(listing)
        else:
            chains.append([listing])
    return chains


def _fits(group: Sequence[Listing], asked: HotelSearch, brands: frozenset[str]) -> bool:
    def any_of(test: str, value: str) -> bool:
        return any(getattr(one, test).casefold() == value.casefold() for one in group)

    if asked.state and not any_of("state", asked.state):
        return False
    if asked.city and not any(words(asked.city) <= words(one.city) for one in group):
        return False
    if asked.zip_code and not any(one.zip.startswith(asked.zip_code) for one in group):
        return False
    if asked.phone and not any_of("phone", phone_digits(asked.phone)):
        return False
    if asked.address:
        number = re.match(r"\d+", asked.address)
        street = _street_words(asked.address)
        if not any(
            number
            and re.match(rf"\s*{number[0]}\b", one.street)
            and (not street or street & _street_words(one.street))
            for one in group
        ):
            return False
    # The chain's own list is newer than the name on an old licence.
    if brands and next((one.brand for one in group if one.brand), "") not in brands:
        return False
    if asked.owner:
        owner = words(asked.owner)
        if not any(
            owner <= words(one.licence.holder if one.licence else one.holder) for one in group
        ):
            return False
    if asked.by_permit and not any(
        one.permit
        and is_new(one.permit, asked.permit_from, asked.permit_to)
        and (one.permit.first_at_address or not asked.new_hotels_only)
        for one in group
    ):
        return False
    if asked.name:
        held = frozenset().union(
            *(words(f"{one.name} {one.brand} {one.chain} {one.city}") for one in group)
        )
        wanted = words(asked.name) or set(asked.name.casefold().split())
        if not wanted <= held:
            return False
    return True


def _site(group: Sequence[Listing]) -> dict[str, JsonValue]:
    """The first website that a source of the hotel prints, or else a page on another site."""
    read = [site_fields(one.website, add_scheme=False) for one in group]
    return next((one for key in read[0] for one in read if one[key]), read[0])


def row(group: Sequence[Listing]) -> dict[str, JsonValue]:
    """One hotel. Its own chain's words come first and the licence fills the gaps."""
    first = group[0]
    licence = next((one.licence for one in group if one.licence), None)
    counts = [(one.rooms, one) for one in group if one.rooms]
    rooms, by = counts[0] if counts else (None, None)
    register = next((one for one in group if one.registered), None)
    permit = register.permit if register else None
    return {
        "name": first.name,
        "kind": register.kind if register else first.kind,
        "brand": first.brand or None,
        "chain": first.chain or None,
        "brand_from": first.brand_from if first.brand else None,
        "rooms": rooms,
        "rooms_from": by.source if by else None,
        "rooms_as_of": by.as_of if by else None,
        "rooms_reason": None if rooms else "No source read here publishes rooms for this hotel.",
        "rooms_on_licence": licence.units if licence and licence.units != rooms else None,
        "operator_domain": next(
            (one.operator_domain for one in group if one.operator_domain), None
        ),
        "licence_holder": (register.holder or None) if register else None,
        "licence_holder_office": (register.holder_place or None) if register else None,
        "licence_number": licence.number if licence else permit.number if permit else None,
        "licence_current": licence.current if licence else True if permit else None,
        "permit_starts": permit.starts if permit else None,
        "earlier_permit_at_address": not permit.first_at_address if permit else None,
        "licence_expires": licence.expires if licence else None,
        "street": first.street,
        "city": first.city,
        "state": first.state,
        "zip": first.zip,
        "phone": next((one.phone for one in group if one.phone), None),
        **_site(group),
        "sources": [
            {"source": one.source, "as_of": one.as_of, "url": one.source_url} for one in group
        ],
    }


def name_brands(listings: Iterable[Listing]) -> None:
    """Give a licensed hotel the brand its name starts with, such as BEST WESTERN STUART."""
    known: dict[tuple[str, ...], tuple[str, str]] = {}
    licences = []
    for one in listings:
        if one.registered or one.source == MAP:
            licences.append(one)
        elif one.brand:
            known.setdefault(_start(one.brand), (one.brand, one.chain))
    for one in licences:
        start = _start(one.name)
        for size in range(min(5, len(start)), 0, -1):
            found = known.get(start[:size])
            if found and len("".join(start[:size])) > 2:
                one.brand, one.chain = found
                paper = "its licence" if one.licence else "its tax permit" if one.permit else MAP
                one.brand_from = f"the hotel's name on {paper}"
                break


def _start(name: str) -> tuple[str, ...]:
    return tuple(word for word in re.findall(r"[^\W_]+", name.casefold()) if word in words(name))


def wanted_brands(asked: str | None, known: set[str]) -> frozenset[str]:
    """Holiday Inn is a brand of its own, not all of Holiday Inn Express."""
    if not asked:
        return frozenset()
    brand = words(asked) or frozenset(asked.casefold().split())
    fits = {name for name in known if words(name) == brand} or {
        name for name in known if brand <= words(name)
    }
    if not fits:
        raise InvalidOptions(f"No hotel here has the brand {asked}. Brands: {sorted(known)}")
    return frozenset(fits)


def chains_asked(listings: Iterable[Listing], asked: HotelSearch) -> set[str]:
    """The chains whose brand is asked for or stands in the name. Hampton Inn is Hilton."""
    known = {one.brand: one.chain for one in listings if one.brand and one.chain}
    if asked.brand:
        return {known[brand] for brand in wanted_brands(asked.brand, set(known))}
    name = words(asked.name or "")
    held = {brand: words(brand) for brand in known}
    return {chain for brand, chain in known.items() if held[brand] and held[brand] <= name}


def find(listings: Iterable[Listing], asked: HotelSearch) -> tuple[list[dict[str, JsonValue]], int]:
    """The hotels that fit and how many of them dropped out for lack of a room count."""
    listings = list(listings)
    name_brands(listings)
    brands = wanted_brands(asked.brand, {one.brand for one in listings if one.brand})
    found = [row(group) for group in join(listings) if _fits(group, asked, brands)]
    without = 0
    if asked.min_rooms or asked.max_rooms:
        least, most = asked.min_rooms or 0, asked.max_rooms or 1_000_000
        without = sum(one["rooms"] is None for one in found)
        found = [
            one for one in found if isinstance(one["rooms"], int) and least <= one["rooms"] <= most
        ]
    wanted = words(asked.name or "")

    def order(one: dict[str, JsonValue]) -> tuple[int, int, str]:
        if asked.by_permit and one["permit_starts"]:
            return 0, -int(str(one["permit_starts"]).replace("-", "")), str(one["name"])
        extra = len(words(str(one["name"])) - wanted) if wanted else 0
        rooms = one["rooms"] if isinstance(one["rooms"], int) else 0
        return extra, -rooms, str(one["name"])

    return sorted(found, key=order), without
