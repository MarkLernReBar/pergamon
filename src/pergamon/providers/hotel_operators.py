"""Which company runs a branded hotel, read from the contact email its chain publishes.

A brand rarely says who operates a franchised hotel. Marriott, IHG and Sonesta publish a contact
email for most hotels, and All the Places reads their hotel lists about once a week. A hotel that
writes from an operator's own domain shows who runs it. Webmail and brand addresses show nothing
and are counted apart. So every count here is a floor.

A crawl often stops early and is fine a week later, so the best of the last eight runs is read. Some
crawlers have lost whole states for months. Then the last good crawl fills those states, and each
hotel says which crawl it comes from. Only the domain of an email is kept.

One hotel can also be looked up by name. That search reads the lists of the other chains too, and
two state registers. Florida's lodging licences give the rooms and holder of every hotel. The hotel
tax permits of Texas give the company behind every hotel. See ``hotel_search``. New hotels come from
the building permits of large cities. See ``hotel_permits``. Where a chain's list has holes,
OpenStreetMap is asked about the one hotel or city. See ``hotel_gaps``.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_errors, note_unread
from pergamon.primitives import Observation, Organization, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import DiskCache, Memory, free_memory
from pergamon.providers.florida_lodging import HOST as _FLORIDA_HOST
from pergamon.providers.florida_lodging import HOTELS, read_florida_lodging
from pergamon.providers.florida_lodging import PUBLISHER as _FLORIDA_PUBLISHER
from pergamon.providers.hotel_gaps import (
    MAP_HOST,
    MAP_LICENSE,
    OpenStreetMap,
    capped_states,
    gap_notes,
    gaps,
)
from pergamon.providers.hotel_permits import PlannedHotels, planned
from pergamon.providers.hotel_search import (
    MAP,
    OWNER_REGISTERS,
    ROOM_REGISTERS,
    HotelSearch,
    Listing,
    chains_asked,
    find,
    florida_listing,
    phone_digits,
    texas_listing,
    words,
)
from pergamon.providers.store_locations import (
    _BACK_DAYS,
    _DISK_DAYS,
    _agree,
    _choose,
    _crawler_counts,
)
from pergamon.providers.texas_hotels import LICENSE as _TEXAS_LICENSE
from pergamon.providers.texas_hotels import PAGE as _TEXAS_PAGE
from pergamon.providers.texas_hotels import PUBLISHER as _TEXAS_PUBLISHER
from pergamon.providers.texas_hotels import may_be_a_person, texas_hotels
from pergamon.providers.utils import site_fields

_LIST_HOST = "data.alltheplaces.xyz"
_FILE_HOST = "alltheplaces-data.openaddresses.io"
_HOSTS = (_LIST_HOST, _FILE_HOST)
_HISTORY = f"https://{_LIST_HOST}/runs/history.json"
_RUNS = f"https://{_FILE_HOST}/runs"
_PROVIDER = "All the Places"
_RECENT_RUNS = 8
_MAX_FILE_BYTES = 40_000_000
_LOST = 1.1  # An older list this many times as long shows that a newer one lost hotels.
_FILES_AT_ONCE = 3  # Each is up to 13 MB, and what is read from it more.
_SAMPLE_BYTES = 1_000_000
_SAMPLE_HOTELS = 20
_MOST_CANDIDATES = 20
_TTL_SECONDS = 21_600
_TIMEOUT_SECONDS = 60.0
_LICENSE = "CC0-1.0, https://creativecommons.org/publicdomain/zero/1.0/"

Chain = Literal["Marriott", "IHG", "Sonesta"]
_CHAINS: dict[Chain, str] = {
    "Marriott": "marriott_hotels",
    "IHG": "ihg_hotels",
    "Sonesta": "sonesta",
}
# None of these gave an email for any hotel when all were read on 2026-12-25.
_SILENT = {
    "Hilton": "hilton",
    "Wyndham": "wyndham",
    "Hyatt": "hyatt",
    "Best Western": "best_western",
    "Choice": "choice_hotels",
    "Extended Stay America": "extended_stay_america",
    "Red Roof": "red_roof_us",
    "Motel 6": "motel6",
    "Drury": "drury_hotels_us",
    "Omni": "omni_hotels",
    "OYO": "oyo",
}

_CRAWLERS: dict[str, str] = {**dict(_CHAINS.items()), **_SILENT}

# A misspelled ending, such as gmail.con, is webmail too.
_WEBMAIL_NAMES = frozenset(
    "aim aol gamil gmai gmail gmal gmial gmx google googlemail hotmail icloud mail msn outlook "
    "protonmail rocketmail yahoo ymail zoho".split()
)
_WEBMAIL = frozenset(
    "126.com 163.com att.net bell.net bellsouth.net cableone.net centurylink.net centurytel.net "
    "charter.net comcast.net consolidated.net cox.net earthlink.net embarqmail.com flash.net "
    "frontier.com frontiernet.net goeaston.net gwtc.net hughes.net juno.com live.com mac.com "
    "mchsi.com me.com midconetwork.com netzero.net nvc.net optonline.net proton.me "
    "ptd.net q.com qq.com qwestoffice.net rogers.com "
    "rr.com sbcglobal.net shaw.ca socket.net suddenlink.net sympatico.ca tds.net telus.net "
    "verizon.net windstream.net yeah.net".split()
)
_BRANDS = frozenset(
    "designhotels.com editionhotels.com elementhotels.com gaylordhotels.com hilton.com hyatt.com "
    "intercontinental.com kimptonhotels.com luxurycollection.com moxyhotels.com redlion.com "
    "redlionhotels.com renaissancehotels.com rlhco.com starwoodhotels.com stregis.com "
    "tributeportfolio.com westin.com whotels.com wyndham.com".split()
)
# A domain named after the brand, such as sheratonexample.com, is the site of one hotel.
_BRAND_NAMES = re.compile(
    r"mar+iot|ritzcarlton|sheraton|courtyard|residenceinn|fairfieldinn|springhill|towneplace"
    r"|holiday-?inn|hi-?exp?|crowneplaza|staybridge|candlewood|sonesta"
    r"|^(?:abvi|aloft|deltahotel|fourpoints|hie|hotelindigo|ihg|lemeridien|protea|voco)"
)
# Two holiday clubs carry a brand name and are companies of their own.
_OWN_COMPANY = frozenset({"holidayinnclub.com"})
_SECOND_LEVEL = frozenset("ac co com gov ne net or org".split())
_SHARED = frozenset({"onmicrosoft.com", "com.com"})
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+")

# Words that many operators share. The longer ones come first, as they are cut from the end.
_GENERIC = sorted(
    "hotel hotels hospitality hosp lodging lodge management mgmt mgt manage managementco group grp "
    "hotelgroup enterprise enterprises company companies co cos corp corporation inc "
    "incorporated llc lp llp ltd limited partners properties property resort resorts "
    "international services usa and the".split(),
    key=len,
    reverse=True,
)

# Two hotels this close share a building or a car park.
_ONE_SITE_KM = 0.4

_FLOOR_NOTE = (
    "Every count is a floor. A hotel counts only when its chain publishes an email on the "
    "operator's own domain. Many hotels of the same operator use webmail or a brand address."
)
_DOMAIN_NOTE = (
    "The operator is read from the company part of the contact email. It can be the manager, the "
    "owner or a parent company, and one company can use several domains. No chain names the "
    "operator itself. sites counts places more than 400 metres apart. Hotels that all stand on "
    "one site can share that site's own website, and then the domain names no operator."
)
_SILENT_NOTE = (
    f"{', '.join(list(_SILENT)[:-1])} and {list(_SILENT)[-1]} published no hotel emails here when "
    "checked on 2026-12-25, so their hotels are missing. chains.coverage checks again."
)
_ROOMS_NOTE = (
    "Only Marriott publishes rooms, and not for every hotel. rooms is null when any hotel of the "
    "operator lacks the number."
)
_MATCH_NOTE = (
    "Operators are matched on the words in their email domain. Each one is a candidate, so check "
    "it against the company's own website."
)

_TOTAL_NOTE = (
    "The company's own website often states the total. Read it with company-site:claims.read and "
    "topics hotels_managed."
)
_STATE_NOTE = (
    "state is where the hotels stand. It does not say where the company has its office, which no "
    "source here gives."
)
_MOST_NOTE = (
    "max_hotels works on a floor. An operator that passes can run many more hotels than the "
    "maximum, so check each one before you call it small or mid-sized."
)
_FIND_NOTE = (
    "hotels.search finds one hotel by name, city, phone or address, with its brand and, where "
    "published, its rooms and operator."
)

Kind = Literal["operator", "webmail", "brand", "none"]
T = TypeVar("T")


def _country_code(value: str) -> str:
    code = {"USA": "US", "UNITED STATES": "US", "CANADA": "CA", "UK": "GB"}.get(
        value.upper(), value.upper()
    )
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError("Use a two-letter country code such as US or CA")
    return code


class _Where(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="US state such as Texas or TX. Elsewhere the region as published.",
    )
    country: str = Field(
        default="US",
        min_length=2,
        max_length=20,
        description="Country of the hotels as a two-letter code.",
    )
    chain: Chain | None = Field(
        default=None,
        description="Only hotels of this chain. No other large US chain publishes hotel emails.",
    )

    @field_validator("country")
    @classmethod
    def _known_country(cls, value: str) -> str:
        return _country_code(value)

    @model_validator(mode="after")
    def _known_state(self) -> _Where:
        if self.state and self.country == "US":
            code = US_STATES.get(self.state.casefold(), self.state.upper())
            if code not in US_STATES.values():
                raise ValueError("Use a US state such as Texas or TX")
            self.state = code
        return self


class OperatorSearch(_Where):
    brand: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Only hotels of this brand, such as Courtyard or Holiday Inn Express.",
    )
    min_hotels: int = Field(
        default=2,
        ge=1,
        le=1_000,
        description=(
            "Fewest hotels the operator must show in the country. A domain with one hotel is "
            "often that hotel's own website."
        ),
    )
    max_hotels: int | None = Field(
        default=None,
        ge=1,
        le=10_000,
        description=(
            "Most hotels the operator may show here. The count is a floor, so the company can "
            "run more. Domains with the same company name are added up first."
        ),
    )
    limit: int = Field(default=20, ge=1, le=200, description="How many operators to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="How many operators to skip.")

    @model_validator(mode="after")
    def _in_order(self) -> OperatorSearch:
        if self.max_hotels is not None and self.max_hotels < self.min_hotels:
            raise ValueError("max_hotels must not be below min_hotels")
        return self


class OperatorHotels(_Where):
    operator: str = Field(
        min_length=2,
        max_length=150,
        description=(
            "Hotel management company by web address, such as example.com, or by name. The web "
            "address is exact. A name is matched on its words."
        ),
    )
    limit: int = Field(default=50, ge=1, le=200, description="How many hotels to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="How many hotels to skip.")

    @field_validator("operator")
    @classmethod
    def _without_mailbox(cls, value: str) -> str:
        value = value.rpartition("@")[2].strip()
        address = re.sub(r"^(?:https?://)?(?:www\.)?", "", value.casefold()).split("/")[0]
        value = address if _DOMAIN.fullmatch(address) else value
        if not re.search(r"[^\W_]{2}", value):
            raise ValueError("Use the name or web address of one company")
        return value


class ChainCoverage(BaseModel, extra="forbid", str_strip_whitespace=True):
    country: str = Field(
        default="US",
        min_length=2,
        max_length=20,
        description="Country for the counts of the chains with emails, as a two-letter code.",
    )

    @field_validator("country")
    @classmethod
    def _known_country(cls, value: str) -> str:
        return _country_code(value)


@dataclass(frozen=True, slots=True)
class _Hotel:
    id: str
    chain: str
    name: str
    brand: str
    rooms: int | None
    street: str | None
    city: str | None
    state: str
    zip: str | None
    country: str
    phone: str | None
    website: str | None
    latitude: float | None
    longitude: float | None
    kind: Kind
    domain: str
    run: str


@dataclass(frozen=True, slots=True)
class _Crawl:
    """The file one chain was read from. Without a run there was none to read."""

    chain: str
    run: str = ""
    read_at: str | None = None
    whole: bool = False
    emails: bool = False
    # An older crawl that filled the states this one lost, and how many hotels came from it.
    older_run: str = ""
    older_hotels: int = 0
    # US states where the list stops at the same round number of hotels.
    capped: frozenset[str] = frozenset()
    # Why the list, or the older list that fills its holes, could not be read now.
    unread: UpstreamError | None = None
    older_unread: bool = False

    @property
    def url(self) -> str:
        return _file_url(self.run, _CRAWLERS[self.chain])

    @property
    def urls(self) -> list[str]:
        runs = [run for run in (self.run, self.older_run) if run]
        return [_file_url(run, _CRAWLERS[self.chain]) for run in runs]


@dataclass(frozen=True, slots=True)
class _Data:
    hotels: tuple[_Hotel, ...]
    crawls: tuple[_Crawl, ...]

    @property
    def unread(self) -> UpstreamError | None:
        return next((crawl.unread for crawl in self.crawls if crawl.unread), None)

    @property
    def partial(self) -> bool:
        return any(crawl.unread or crawl.older_unread for crawl in self.crawls)


def _file_url(run: str, crawler: str) -> str:
    return f"{_RUNS}/{run}/output/{crawler}.geojson"


def _company_domain(host: str) -> str:
    """The part of a mail host that a company registers. mail.example.com is example.com."""
    labels = host.strip(".").split(".")
    keep = 2
    if len(labels) > 2:
        national = len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL
        keep = 3 if national or ".".join(labels[-2:]) in _SHARED else 2
    return ".".join(labels[-keep:])


@lru_cache(8_192)
def _read_domain(host: str) -> tuple[Kind, str]:
    host = host.strip().casefold()
    if not _DOMAIN.fullmatch(host):
        return "none", ""
    domain = _company_domain(host)
    if domain in _WEBMAIL or host in _WEBMAIL or domain.split(".")[0] in _WEBMAIL_NAMES:
        return "webmail", domain
    if domain in _OWN_COMPANY:
        return "operator", domain
    if domain in _BRANDS or _BRAND_NAMES.search(domain):
        return "brand", domain
    return "operator", domain


def _text(value: Any) -> str | None:
    return str(value).strip() or None if value not in (None, "") else None


def _rooms(value: Any) -> int | None:
    """Zero is what the chain sends when it does not give the number."""
    text = str(value or "")
    return int(text) if text.isascii() and text.isdigit() and int(text) else None


def _hotel(feature: dict[str, Any], chain: str, run: str) -> _Hotel:
    tags = feature["properties"]
    point = (feature.get("geometry") or {}).get("coordinates") or [None, None]
    known = all(isinstance(number, int | float) for number in point[:2])
    kind, domain = _read_domain(str(tags.get("email") or "").rpartition("@")[2])
    name = _text(tags.get("name")) or chain
    return _Hotel(
        id=str(feature["id"]),
        chain=chain,
        name=name,
        brand=_text(tags.get("brand")) or "not stated",
        rooms=_rooms(tags.get("capacity:rooms")),
        street=_text(tags.get("addr:street_address")) or _text(tags.get("addr:full")),
        city=_text(tags.get("addr:city")),
        state=_text(tags.get("addr:state")) or "not stated",
        zip=_text(tags.get("addr:postcode")),
        country=(_text(tags.get("addr:country")) or "").upper(),
        phone=_text(tags.get("phone")),
        website=_text(tags.get("website")),
        latitude=point[1] if known else None,
        longitude=point[0] if known else None,
        kind=kind,
        domain=domain,
        run=run,
    )


def _features(content: bytes, *, cut: bool = False) -> Iterable[dict[str, Any]]:
    """One feature per line. The last line of a file that was cut off cannot be read."""
    for line in io.BytesIO(content):
        text = line.strip().rstrip(b",")
        if b'"Feature"' not in text[:40]:
            continue
        try:
            feature = json.loads(text)
        except ValueError as exc:
            if cut and not line.endswith(b"\n"):
                return
            raise UpstreamError(f"{_PROVIDER} sent a hotel file that cannot be read") from exc
        if not isinstance(feature.get("properties"), dict) or "id" not in feature:
            raise UpstreamError(f"{_PROVIDER} changed the layout of its hotel files")
        yield feature


def _read_chain(content: bytes, chain: str, run: str) -> tuple[list[_Hotel], _Crawl]:
    whole = content.rstrip().endswith(b"]}")
    hotels = {}
    for feature in _features(content, cut=not whole):
        hotel = _hotel(feature, chain, run)
        hotels[hotel.id] = hotel
    if not hotels or not any(hotel.country for hotel in hotels.values()):
        raise UpstreamError(f"{_PROVIDER} sent no readable hotels for {chain}")
    time = re.search(rb'"spider:collection_time": ?"([^"]+)"', content[:2_000])
    emails = any(hotel.kind != "none" for hotel in hotels.values())
    read_at = time[1].decode() if time else None
    capped = capped_states(hotel.state for hotel in hotels.values() if hotel.country == "US")
    return list(hotels.values()), _Crawl(chain, run, read_at, whole, emails, capped=capped)


def _filled(new: list[_Hotel], old: Sequence[_Hotel], lost: float) -> list[_Hotel]:
    """The new list, with the hotels of an older one in the states where the new one lost many.

    The older one must have at least ``lost`` times as many there.
    """

    def place(hotel: _Hotel) -> tuple[str, str]:
        return hotel.country, hotel.state

    now, before = Counter(map(place, new)), Counter(map(place, old))
    ids = {hotel.id for hotel in new}
    doors = {(hotel.street, hotel.zip) for hotel in new if hotel.street}
    return [
        *new,
        *(
            hotel
            for hotel in old
            if before[place(hotel)] > lost * now[place(hotel)]
            and hotel.id not in ids
            and (hotel.street, hotel.zip) not in doors
        ),
    ]


def _core(name: str) -> str:
    """A company name in one word, without endings such as hotels or management."""
    name = name.removeprefix("the") if len(name) > 5 else name
    while ending := next((e for e in _GENERIC if name.endswith(e) and len(name) > len(e) + 1), ""):
        name = name.removesuffix(ending)
    return name


def _compact(text: str) -> str:
    plain = re.sub(r"['\u2019.]", "", text.casefold()).replace("&", " and ")
    return "".join(re.findall(r"[^\W_]+", plain))


def _candidates(asked: str, domains: Iterable[str]) -> dict[str, str]:
    """Each domain that may belong to a name and how well it fits."""
    whole, core = _compact(asked), _core(_compact(asked))
    if core in _GENERIC:
        raise InvalidOptions("Use the name of one company, not only words such as hotel group")
    found = {}
    for domain in domains:
        label = _compact(domain.split(".")[0])
        if label == whole or _core(label) == core:
            found[domain] = "same name"
        elif len(core) >= 4 and (label.startswith(core) or (len(core) > 5 and core in label)):
            found[domain] = "part of the name"
    return found


def _apart(one: _Hotel, other: _Hotel) -> bool:
    if None in (one.latitude, one.longitude, other.latitude, other.longitude):
        return (one.street, one.zip) != (other.street, other.zip)
    north = cast(float, one.latitude) - cast(float, other.latitude)
    east = cast(float, one.longitude) - cast(float, other.longitude)
    east *= math.cos(math.radians(cast(float, one.latitude)))
    return 111.2 * math.hypot(north, east) > _ONE_SITE_KM


def _sites(hotels: Sequence[_Hotel]) -> int:
    found: list[_Hotel] = []
    for hotel in hotels:
        if all(_apart(hotel, known) for known in found):
            found.append(hotel)
    return len(found)


def _operator(domain: str, hotels: Sequence[_Hotel]) -> dict[str, JsonValue]:
    with_rooms = [hotel.rooms for hotel in hotels if hotel.rooms]
    whole = len(with_rooms) == len(hotels)

    def by(read: Callable[[_Hotel], str]) -> JsonValue:
        return dict(Counter(sorted(map(read, hotels))).most_common())

    return {
        "operator_domain": domain,
        "hotels": len(hotels),
        "sites": _sites(hotels),
        "rooms": sum(with_rooms) if whole else None,
        "rooms_reason": None
        if whole
        else f"Rooms are published for {len(with_rooms)} of {len(hotels)} hotels.",
        "hotels_with_rooms": len(with_rooms),
        "rooms_at_those_hotels": sum(with_rooms) if with_rooms else None,
        "chains": by(lambda hotel: hotel.chain),
        "brands": by(lambda hotel: hotel.brand),
        "states": by(lambda hotel: hotel.state),
    }


def _hotel_row(hotel: _Hotel) -> dict[str, JsonValue]:
    return {
        "name": hotel.name,
        "brand": hotel.brand,
        "chain": hotel.chain,
        "operator_domain": hotel.domain,
        "rooms": hotel.rooms,
        "street": hotel.street,
        "city": hotel.city,
        "state": hotel.state,
        "zip": hotel.zip,
        "country": hotel.country,
        "phone": hotel.phone,
        **site_fields(hotel.website, add_scheme=False),
        "latitude": hotel.latitude,
        "longitude": hotel.longitude,
        "crawl_date": hotel.run[:10],
        "id": hotel.id,
    }


def _group(hotels: Iterable[_Hotel]) -> dict[str, list[_Hotel]]:
    found: defaultdict[str, list[_Hotel]] = defaultdict(list)
    for hotel in hotels:
        if hotel.kind == "operator":
            found[hotel.domain].append(hotel)
    return found


def _same_names(groups: dict[str, list[_Hotel]]) -> dict[str, list[str]]:
    """Domains such as example.com and examplehotels.com that read as one company name."""
    names: defaultdict[str, list[str]] = defaultdict(list)
    for domain in groups:
        name = _core(_compact(domain.split(".")[0]))
        if len(name) > 2:
            names[name].append(domain)
    return {
        domain: [other for other in sorted(held) if other != domain]
        for held in names.values()
        if len(held) > 1
        for domain in held
    }


def _in_place(hotels: Iterable[_Hotel], asked: _Where) -> list[_Hotel]:
    state = asked.state.casefold() if asked.state else None
    return [
        hotel
        for hotel in hotels
        if (state is None or hotel.state.casefold() == state)
        and (asked.chain is None or hotel.chain == asked.chain)
    ]


async def _nothing() -> None:
    return None


async def _or_error(work: Awaitable[T]) -> T | UpstreamError:
    try:
        return await work
    except UpstreamError as error:
        return error


def _unread_notes(crawls: Iterable[_Crawl]) -> list[str]:
    crawls = list(crawls)
    return [
        *(
            f"The {crawl.chain} list could not be read now, so its hotels are missing. Try the "
            "same call again."
            for crawl in crawls
            if crawl.unread
        ),
        *(
            f"An older {crawl.chain} list, which has hotels that the newest one lost, could not be "
            "read now. Try the same call again."
            for crawl in crawls
            if crawl.older_unread
        ),
    ]


def _older_note(crawl: _Crawl) -> str:
    return (
        f"The {crawl.chain} crawl of {crawl.run[:10]} lost hotels, so {crawl.older_hotels:,} come "
        f"from the crawl of {crawl.older_run[:10]}. Some of them may have closed or left the chain."
    )


class HotelOperatorsAdapter(SourceAdapter):
    provider_id = "hotel-operators"
    # The open data portals of Texas and the five cities are providers of their own.
    discovery_hosts = (*_HOSTS, _FLORIDA_HOST, MAP_HOST)

    def __init__(
        self, http: HttpGateway, token: str | None = None, disk: DiskCache | None = None
    ) -> None:
        super().__init__()
        self._http = http
        self._token = token
        self._disk = disk or DiskCache(None, "all-the-places", _DISK_DAYS)
        self._map = OpenStreetMap(http)
        self._turn = asyncio.Semaphore(_FILES_AT_ONCE)
        self._memory = Memory(_TTL_SECONDS)

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Hotel operators by contact email",
            description=(
                "Hotel management companies and the branded hotels they run, read from the domain "
                "of the contact email that Marriott, IHG and Sonesta publish for each hotel. "
                "Counts are floors. Other large chains publish no hotel email. Finds one hotel by "
                "name with its brand, its rooms for Marriott hotels and for every hotel in "
                "Florida, and the company behind every hotel in Florida and Texas. Lists new "
                "hotels from the building permits of five large cities."
            ),
            homepage="https://www.alltheplaces.xyz/",
            license=_LICENSE,
            attribution="All the Places",
            capabilities=(
                CapabilityDescriptor(
                    id="operators.search",
                    summary=(
                        "Which hotel management companies run many branded hotels, such as "
                        "Marriott or IHG franchises, in the US or in one state?"
                    ),
                    input_model=OperatorSearch,
                ),
                CapabilityDescriptor(
                    id="operators.hotels",
                    summary=(
                        "Which hotels does this hospitality management company operate, how "
                        "many and under which brands?"
                    ),
                    input_model=OperatorHotels,
                ),
                CapabilityDescriptor(
                    id="hotels.search",
                    summary=(
                        "Which company runs this hotel, what brand is it, who owns it and how many "
                        "rooms does it have? Finds one hotel, or all in a city, by name, phone, "
                        "owner or rooms, and new hotels in Texas by the start of their tax permit."
                    ),
                    input_model=HotelSearch,
                ),
                CapabilityDescriptor(
                    id="hotels.planned",
                    summary=(
                        "Which new hotels are planned or under construction? Reads the building "
                        "permits of New York, Chicago, Los Angeles, Austin and Seattle, with "
                        "stories, rooms, owner and builder."
                    ),
                    input_model=PlannedHotels,
                ),
                CapabilityDescriptor(
                    id="chains.coverage",
                    summary=(
                        "Which hotel chains publish a contact email that shows who operates each "
                        "hotel, and for how many hotels?"
                    ),
                    input_model=ChainCoverage,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, OperatorSearch):
            return self._search(await self._hotels(options.chain), options)
        if isinstance(options, OperatorHotels):
            return self._list(await self._hotels(options.chain), options)
        if isinstance(options, PlannedHotels):
            return await self._planned(options)
        if isinstance(options, HotelSearch):
            return await self._find(options)
        if isinstance(options, ChainCoverage):
            return await self._coverage(await self._hotels(), options)
        raise KeyError(capability_id)

    async def _get(self, url: str, part: str = "") -> HttpResult | None:
        """A file or a part of it. Nothing when a run has no such file or an empty one."""
        # A compressed reply would make byte offsets meaningless.
        headers = {"Range": f"bytes={part}", "Accept-Encoding": "identity"} if part else None
        result = await self._http.get(
            url,
            allowed_hosts=_HOSTS,
            headers=headers,
            timeout_seconds=_TIMEOUT_SECONDS,
            max_bytes=_MAX_FILE_BYTES,
        )
        if result.status_code in (404, 416):
            return None
        ensure_success(result, provider=_PROVIDER)
        return result if result.content else None

    async def _run_file(self, url: str) -> bytes | None:
        """A file of one run. It never changes, so a copy on disk is as good."""
        if (held := await asyncio.to_thread(self._disk.read, url)) is not None:
            return held
        result = await self._get(url)
        if result is None:
            return None
        await asyncio.to_thread(self._disk.write, url, result.content)
        return result.content

    async def _runs(self) -> tuple[str, ...]:
        """The runs of half a year, the newest first. The list is not in order."""
        result = await self._get(_HISTORY)
        rows = result.json() if result else None
        runs = sorted(
            {
                str(row.get("run_id"))
                for row in (rows if isinstance(rows, list) else [])
                if isinstance(row, dict) and re.fullmatch(r"[\d-]{19}", str(row.get("run_id")))
            },
            reverse=True,
        )
        if not runs:
            raise UpstreamError(f"{_PROVIDER} sent no readable list of runs")
        first = (date.fromisoformat(runs[0][:10]) - timedelta(days=_BACK_DAYS)).isoformat()
        return tuple(run for run in runs if run[:10] >= first)

    async def _series(self) -> dict[str, dict[str, int]]:
        """How many hotels each crawler found, by run from the newest to the oldest.

        One small file has the counts of all crawlers, so no hotel file is opened to compare them.
        """

        async def counts(run: str) -> dict[str, int]:
            content = await self._run_file(f"{_RUNS}/{run}/stats/_results.json")
            found = _crawler_counts(content) if content else {}
            return {name: found.get(name, 0) for name in _CRAWLERS.values()}

        async def build() -> dict[str, dict[str, int]]:
            runs = await self._runs()
            series = dict(zip(runs, await asyncio.gather(*map(counts, runs)), strict=True))
            if not any(any(found.values()) for found in series.values()):
                raise UpstreamError(f"{_PROVIDER} sent no readable counts of its hotel files")
            return series

        return await self._memory.remember("series", build)

    async def _best(self, chain: str, counts: dict[str, int]) -> tuple[list[_Hotel], _Crawl] | None:
        """The newest whole file of some runs. One that is far smaller than usual was cut short."""
        left, short = dict(counts), None
        while (at := _choose(list(left.values()))) is not None:
            run = list(left)[at]
            content = await self._run_file(_file_url(run, _CRAWLERS[chain]))
            if content is None:
                left[run] = 0
                continue
            read = await asyncio.to_thread(_read_chain, content, chain, run)
            if read[1].whole:
                return read
            short, left[run] = short or read, 0
        return short

    async def _chain(
        self, chain: str, series: dict[str, dict[str, int]]
    ) -> tuple[list[_Hotel], _Crawl]:
        counts = {run: found[_CRAWLERS[chain]] for run, found in series.items()}
        recent = dict(list(counts.items())[:_RECENT_RUNS])
        async with self._turn:
            read = await self._best(chain, recent)
            # A crawler that failed for weeks can have a longer list from before.
            before = list(counts.values())[_RECENT_RUNS:]
            back = _choose(before)
            usual = list(counts)[_RECENT_RUNS + back] if back is not None else ""
            if not usual or (read and counts[usual] <= _LOST * counts[read[1].run]):
                return read or ([], _Crawl(chain))
            try:
                older = await self._best(chain, {usual: counts[usual]})
            except UpstreamError:
                if read is None:
                    raise
                note_unread()
                return read[0], replace(read[1], older_unread=True)
        if older is None or read is None:
            return older or read or ([], _Crawl(chain))
        (new, crawl), (old, _) = read, older
        # Crawls that agree show a chain that shrank, unless most of a state is gone.
        agreed = sum(_agree(counts[crawl.run], count) for count in recent.values()) >= 3
        hotels = _filled(new, old, 2 if agreed else _LOST)
        added = len(hotels) - len(new)
        if not added:
            return new, crawl
        return hotels, replace(
            crawl,
            older_run=usual,
            older_hotels=added,
            capped=crawl.capped | older[1].capped,
        )

    async def _lists(self, chains: Iterable[str]) -> _Data:
        """The lists of some chains. Each is kept by itself, so only one that failed is read again.

        A list that cannot be read does not take the others away.
        """
        series = await self._series()

        async def one(chain: str) -> tuple[list[_Hotel], _Crawl]:
            async def build() -> tuple[list[_Hotel], _Crawl]:
                hotels, crawl = await self._chain(chain, series)
                free_memory()
                if chain in _SILENT:  # Only the search of US hotels uses these.
                    hotels = [hotel for hotel in hotels if hotel.country == "US"]
                return hotels, crawl

            try:
                return await self._memory.remember(f"list {chain}", build)
            except UpstreamError as error:
                note_unread()
                return [], _Crawl(chain, unread=error)

        read = await asyncio.gather(*map(one, chains))
        return _Data(
            tuple(hotel for hotels, _ in read for hotel in hotels),
            tuple(crawl for _, crawl in read),
        )

    async def _hotels(self, needed: Chain | None = None) -> _Data:
        """The chains with emails. An error when none can be read, or not the one that is needed."""
        data = await self._lists(_CHAINS)
        if not any(crawl.emails for crawl in data.crawls):
            raise data.unread or UpstreamError(
                f"{_PROVIDER} no longer sends hotel emails that can be read"
            )
        for crawl in data.crawls:
            if crawl.unread and crawl.chain == needed:
                raise crawl.unread
        return data

    @staticmethod
    def _chains(data: _Data, country: str) -> list[dict[str, JsonValue]]:
        rows: list[dict[str, JsonValue]] = []
        uses = {
            domain: len(held)
            for domain, held in _group(
                hotel for hotel in data.hotels if hotel.country == country
            ).items()
        }
        for crawl in data.crawls:
            hotels = [h for h in data.hotels if h.chain == crawl.chain and h.country == country]
            kinds = Counter(hotel.kind for hotel in hotels)
            shared = sum(1 for h in hotels if h.kind == "operator" and uses[h.domain] > 1)
            rows.append(
                {
                    "chain": crawl.chain,
                    "publishes_hotel_emails": crawl.emails if crawl.run else None,
                    "hotels": len(hotels) if crawl.run else None,
                    "with_email": len(hotels) - kinds["none"] if crawl.run else None,
                    "with_domain_of_several_hotels": shared if crawl.run else None,
                    "with_domain_of_one_hotel": kinds["operator"] - shared if crawl.run else None,
                    "with_webmail": kinds["webmail"] if crawl.run else None,
                    "with_brand_address": kinds["brand"] if crawl.run else None,
                    "with_rooms": sum(1 for h in hotels if h.rooms) if crawl.run else None,
                    "crawl_date": crawl.run[:10] or None,
                    "hotel_list_read_at": crawl.read_at,
                    "file_is_whole": crawl.whole if crawl.run else None,
                }
            )
        return rows

    @staticmethod
    def _gaps(data: _Data, country: str, state: str | None = None) -> list[str]:
        notes = _unread_notes(data.crawls)
        here = [hotel.state.casefold() for hotel in data.hotels if hotel.country == country]
        if data.unread:
            pass  # The place can be in the list that is missing.
        elif not here:
            notes.append(f"These chains list no hotel in {country}. Check the country code.")
        elif state and state.casefold() not in here:
            names = ", ".join(
                sorted({hotel.state for hotel in data.hotels if hotel.country == country})[:60]
            )
            notes.append(f"These chains list no hotel in {state}. Regions as published: {names}.")
        for crawl in data.crawls:
            if crawl.unread:
                continue
            if not crawl.run:
                notes.append(
                    f"No crawl of {crawl.chain} in the last {_BACK_DAYS} days has a file, so its "
                    "hotels are missing."
                )
            elif not crawl.emails:
                notes.append(
                    f"The {crawl.chain} file of {crawl.run[:10]} gives no email, so its hotels "
                    "are not counted."
                )
            elif not crawl.whole:
                notes.append(
                    f"The {crawl.chain} file of {crawl.run[:10]} stops early, so hotels are "
                    "missing."
                )
            if crawl.older_hotels:
                notes.append(_older_note(crawl))
        return notes

    def _result(
        self,
        data: _Data,
        asked: _Where,
        body: dict[str, JsonValue],
        notes: Sequence[str],
        primitives: list[Primitive],
        page: Page,
    ) -> AdapterResult:
        return AdapterResult(
            data={
                **body,
                "coverage": cast("list[JsonValue]", self._chains(data, asked.country)),
                "chains_without_hotel_emails": list(_SILENT),
                "notes": [*self._gaps(data, asked.country, asked.state), *notes],
            },
            source_urls=[*(url for crawl in data.crawls for url in crawl.urls), _HISTORY],
            page=page,
            primitives=primitives,
            partial=data.partial,
            cache_ttl_seconds=_TTL_SECONDS,
        )

    def _organization(self, row: dict[str, JsonValue], data: _Data) -> Organization:
        domain = str(row["operator_domain"])
        every = row.get("hotels_in_country", row["hotels"])
        # A state, chain or brand was asked for, so the first number is only a part.
        part = f" of those asked for, out of {every}," if every != row["hotels"] else ""
        return Organization(
            id=f"{self.provider_id}:operator:{domain}",
            provider=self.provider_id,
            title=domain,
            name=domain,
            summary=f"At least {row['hotels']} branded hotels{part} use an email on {domain}.",
            identifiers={"domain": domain},
            updated_at=self._read_on(data),
            attributes=row,
        )

    @staticmethod
    def _read_on(data: _Data) -> datetime:
        oldest = min(crawl.run[:10] for crawl in data.crawls if crawl.run)
        return datetime.fromisoformat(f"{oldest}T00:00:00+00:00")

    def _search(self, data: _Data, asked: OperatorSearch) -> AdapterResult:
        here = [hotel for hotel in data.hotels if hotel.country == asked.country]
        everywhere = _group(here)
        fits = _in_place(here, asked)
        if asked.brand:
            brand = _compact(asked.brand)
            brands = {hotel.brand for hotel in here}
            # Holiday Inn is a brand of its own, not all of Holiday Inn Express.
            wanted = {b for b in brands if _compact(b) == brand} or {
                b for b in brands if brand in _compact(b)
            }
            if not wanted:
                if data.unread:
                    raise data.unread  # The brand can be in the list that is missing.
                known = ", ".join(sorted(brands))
                raise InvalidOptions(f"No hotel here has the brand {asked.brand}. Brands: {known}")
            fits = [hotel for hotel in fits if hotel.brand in wanted]
        most = asked.max_hotels or len(here)
        same_name = _same_names(everywhere)
        larger: list[str] = []
        rows: list[dict[str, JsonValue]] = []
        for domain, hotels in _group(fits).items():
            total = len(everywhere[domain])
            others = {other: len(everywhere[other]) for other in same_name.get(domain, [])}
            if not asked.min_hotels <= total <= most:
                continue
            if total + sum(others.values()) > most:
                larger.append(domain)
                continue
            rows.append(
                {
                    **_operator(domain, hotels),
                    "hotels_in_country": total,
                    "count_is": "a floor",
                    **({"same_name_domains": cast(JsonValue, others)} if others else {}),
                }
            )
        rows.sort(key=lambda row: (-cast(int, row["hotels"]), str(row["operator_domain"])))
        shown = rows[asked.offset : asked.offset + asked.limit]
        notes = [
            _FLOOR_NOTE,
            self._seen(here, data),
            _DOMAIN_NOTE,
            _SILENT_NOTE,
            _ROOMS_NOTE,
            _TOTAL_NOTE,
        ]
        if asked.max_hotels:
            notes.insert(0, _MOST_NOTE)
        if larger:
            notes.append(
                f"Left out, as another domain with the same company name takes them over "
                f"max_hotels: {', '.join(sorted(larger))}."
            )
        if asked.state:
            notes.append(_STATE_NOTE)
        if asked.state or asked.chain or asked.brand:
            notes.append(
                "hotels, rooms, brands and states cover the hotels that fit. hotels_in_country "
                "covers all, and min_hotels and max_hotels apply to it."
            )
        end = asked.offset + len(shown)
        return self._result(
            data,
            asked,
            {"operators": cast("list[JsonValue]", shown), "operators_found": len(rows)},
            notes,
            [self._organization(row, data) for row in shown],
            Page(total=len(rows), next_cursor=str(end) if shown and end < len(rows) else None),
        )

    def _list(self, data: _Data, asked: OperatorHotels) -> AdapterResult:
        groups = _group(hotel for hotel in data.hotels if hotel.country == asked.country)
        if _DOMAIN.fullmatch(asked.operator):
            kind, domain = _read_domain(asked.operator)
            if kind != "operator":
                raise InvalidOptions(
                    f"{domain} is {'a webmail' if kind == 'webmail' else 'a hotel brand'} address. "
                    "It does not show who runs a hotel. Use the web address of the operator"
                )
            matches = {domain: "exact web address"} if domain in groups else {}
        else:
            matches = _candidates(asked.operator, groups)
        best = [d for d, how in matches.items() if how != "part of the name"] or list(matches)
        best.sort(key=lambda domain: (-len(groups[domain]), domain))
        others = sorted(set(matches) - set(best), key=lambda d: (-len(groups[d]), d))
        kept = [
            (domain, hotels)
            for domain in best[:_MOST_CANDIDATES]
            if (hotels := _in_place(groups[domain], asked))
        ]
        operators: list[dict[str, JsonValue]] = [
            {**_operator(d, hotels), "match": matches[d], "hotels_in_country": len(groups[d])}
            for d, hotels in kept
        ]
        listed = [
            hotel
            for _, hotels in kept
            for hotel in sorted(hotels, key=lambda h: (h.state, h.city or "", h.name, h.id))
        ]
        shown = listed[asked.offset : asked.offset + asked.limit]
        here = [hotel for hotel in data.hotels if hotel.country == asked.country]
        notes = [
            _FLOOR_NOTE,
            self._seen(here, data),
            _DOMAIN_NOTE,
            _SILENT_NOTE,
            _ROOMS_NOTE,
            _TOTAL_NOTE,
        ]
        if not matches:
            notes.insert(
                0,
                "No hotel email uses a domain that fits. That does not show that the company runs "
                "no hotels. Its domain may be an abbreviation, so try its web address. Independent "
                f"hotels are not in this list. {_FIND_NOTE}",
            )
            if self._is_hotel(asked.operator, here):
                notes.insert(
                    0,
                    f"{asked.operator} reads as a hotel or a brand, not as an operator. Call "
                    "hotels.search with it as name.",
                )
        elif not _DOMAIN.fullmatch(asked.operator):
            notes.insert(0, _MATCH_NOTE)
        if matches and not kept:
            notes.insert(0, "The operator has hotels here, but none that fits the state and chain.")
        if len(best) > _MOST_CANDIDATES:
            notes.insert(
                0,
                f"{len(best)} domains fit this name and the {_MOST_CANDIDATES} with most hotels "
                "are shown. Use the web address of the operator.",
            )
        end = asked.offset + len(shown)
        places: list[Primitive] = [self._place(hotel) for hotel in shown]
        return self._result(
            data,
            asked,
            {
                "asked": asked.operator,
                "operators": cast("list[JsonValue]", operators),
                "other_candidates": [
                    {"operator_domain": d, "hotels": len(groups[d])}
                    for d in others[:_MOST_CANDIDATES]
                ],
                "hotels_found": len(listed),
                "hotels": [_hotel_row(hotel) for hotel in shown],
            },
            notes,
            [*(self._organization(row, data) for row in operators), *places],
            Page(total=len(listed), next_cursor=str(end) if shown and end < len(listed) else None),
        )

    @staticmethod
    def _seen(hotels: Sequence[_Hotel], data: _Data) -> str:
        shown = sum(hotel.kind == "operator" for hotel in hotels)
        read = [crawl.chain for crawl in data.crawls if not crawl.unread]
        who = "The three chains list" if len(read) == len(_CHAINS) else f"{' and '.join(read)} list"
        return (
            f"{who} {len(hotels):,} hotels in this country and {shown:,} of them "
            "show an operator's domain. Hotels of all other chains and independent hotels are not "
            "counted."
        )

    @staticmethod
    def _is_hotel(asked: str, hotels: Sequence[_Hotel]) -> bool:
        wanted = words(asked)
        brands = {hotel.brand for hotel in hotels} | set(_CRAWLERS)
        return bool(wanted) and (
            any(name and name <= wanted for name in map(words, brands))
            or any(wanted <= words(f"{h.name} {h.brand} {h.city}") for h in hotels)
        )

    async def _quiet(self) -> _Data:
        """The chains that publish no email. Their lists still give name, brand and address."""

        return await self._lists(_SILENT)

    async def _find(self, asked: HotelSearch) -> AdapterResult:
        # The other chains give no rooms and no owner, so only a register can add those.
        licensed = asked.state is None or asked.state in ROOM_REGISTERS
        taxed = asked.state in (None, "TX")
        all_chains = licensed or taxed or not (asked.min_rooms or asked.max_rooms or asked.owner)
        texas = texas_hotels(self._http)
        lists, others, lodging_file, permit_file = await asyncio.gather(
            _or_error(self._hotels()),
            _or_error(self._quiet() if all_chains else _nothing()),
            _or_error(read_florida_lodging(self._http) if licensed else _nothing()),
            _or_error(texas.permits(self._http, self._token, self._disk) if taxed else _nothing()),
        )
        read = (lists, others, lodging_file, permit_file)
        failed = [one for one in read if isinstance(one, UpstreamError)]
        note_errors(failed)
        data = None if isinstance(lists, UpstreamError) else lists
        quiet = None if isinstance(others, UpstreamError) else others
        register = None if isinstance(lodging_file, UpstreamError) else lodging_file
        permits = None if isinstance(permit_file, UpstreamError) else permit_file
        # The register of the state that is asked for has most of its hotels.
        if failed and (asked.state in OWNER_REGISTERS and not (register or permits)):
            raise failed[-1]
        if data is None and not (register or permits):
            raise failed[0]
        parts = [part for part in (data, quiet) if part]
        partial = bool(failed) or any(part.partial for part in parts)
        listings = [
            Listing(
                source=f"{hotel.chain} hotel list read by {_PROVIDER}",
                source_url=_file_url(hotel.run, _CRAWLERS[hotel.chain]),
                as_of=hotel.run[:10],
                name=hotel.name,
                street=hotel.street or "",
                city=hotel.city or "",
                state=hotel.state,
                zip=hotel.zip or "",
                phone=phone_digits(hotel.phone or ""),
                rooms=hotel.rooms,
                brand=hotel.brand if hotel.brand != "not stated" else "",
                chain=hotel.chain,
                operator_domain=hotel.domain if hotel.kind == "operator" else "",
                website=hotel.website or "",
            )
            for part in parts
            for hotel in part.hotels
            if hotel.country == "US"
        ]
        notes = _unread_notes(crawl for part in parts for crawl in part.crawls)
        for one_part, what in (
            (lists, f"hotel lists of {', '.join(_CHAINS)}"),
            (others, "hotel lists of the other chains"),
            (lodging_file, "lodging licences of Florida"),
            (permit_file, "hotel tax permits of Texas"),
        ):
            if isinstance(one_part, UpstreamError):
                notes.append(f"The {what} could not be read now.")
        try:
            chains = chains_asked(listings, asked)
        except InvalidOptions as error:
            for source in (lists, others):
                unread = source.unread if isinstance(source, _Data) else source
                if unread:
                    raise unread from error  # The brand can be in the list that is missing.
            raise
        holes = [
            gap
            for gap in gaps(
                ((one.chain, one.brand, one.state) for one in listings),
                {crawl.chain: crawl.capped for part in parts for crawl in part.crawls},
            )
            if (not chains or gap.chain in chains)
            and (not asked.state or gap.state in (asked.state, ""))
        ]
        if register:
            listings += [
                florida_listing(lodging, register.updated)
                for lodging in register.licenses
                if lodging.rank in HOTELS
            ]
        private = 0
        if permits:
            private = permits.private
            owned: dict[str, tuple[str, str]] = {}
            try:
                if asked.owner:
                    owned = await texas.owned_by(self._http, self._token, words(asked.owner))
            except (UpstreamError, InvalidOptions) as error:
                if asked.state:
                    raise
                partial = partial or isinstance(error, UpstreamError)
                notes.append(f"Hotels in Texas are not in this answer. {error.message}.")
            for permit in permits.permits:
                one = texas_listing(permit, permits.updated, _TEXAS_PAGE)
                one.holder, one.holder_place = owned.get(permit.taxpayer, ("", ""))
                listings.append(one)
        found, without = find(listings, asked)
        mapped = False
        # The map answers for one city and not for a whole state.
        if quiet and (asked.city or asked.zip_code) and not asked.owner and (holes or not found):
            try:
                found, without = find([*listings, *await self._map.hotels(asked)], asked)
                mapped = any(
                    source["source"] == MAP for one in found for source in cast(Any, one["sources"])
                )
            except UpstreamError:
                partial = True
                notes.append("OpenStreetMap, the second source for such hotels, did not answer.")
        shown = found[asked.offset : asked.offset + asked.limit]
        try:
            await self._name_owners(shown)
        except UpstreamError:
            partial = True
            notes.append(
                "Texas did not give the names of the taxpayers in time, so licence_holder is empty "
                "for some hotels there. The same search often has them a minute later."
            )
        # A permit can carry the name of a private host. With no company behind it, none is shown.
        named = [
            one
            for one in shown
            if one["licence_holder"]
            or not one["permit_starts"]
            or len(cast(Any, one["sources"])) > 1
            or not may_be_a_person(str(one["name"]))
        ]
        private, shown = private + len(shown) - len(named), named
        rooms_note = (
            "Rooms come from Marriott's own list and, in Florida, from the state lodging licence "
            "of every hotel and motel."
        )
        if asked.state == "TX":
            rooms_note = (
                "Only Marriott publishes rooms in Texas. The state publishes no rooms and no "
                "revenue of a hotel in its open data."
            )
        elif asked.state and not licensed:
            rooms_note = (
                "No public register read here gives the rooms or owner of every hotel in "
                f"{asked.state}. Only Marriott publishes rooms there. Rooms and owners of "
                "independent hotels are not covered, and neither are independent hotels themselves."
            )
        elif not asked.state:
            rooms_note += (
                " Independent hotels outside Florida and Texas are not in any list read here, so "
                "their rooms and owners are not covered."
            )
        if not found:
            notes.append(
                "No hotel fits. That does not show that the hotel does not exist. Try fewer words "
                "of the name with its city. For a hotel outside the lists, read its own website "
                "with company-site:claims.read."
            )
        elif mapped:
            notes.append(
                "Some hotels come from OpenStreetMap, which volunteers write. It has no date for a "
                "hotel, so check that the hotel is open and still has this brand."
            )
        if quiet:
            notes += gap_notes(holes, asked.state)
        older = [c for part in parts for c in part.crawls if c.older_hotels]
        notes += [_older_note(crawl) for crawl in older if not chains or crawl.chain in chains]
        notes.append(rooms_note)
        if without:
            notes.append(
                f"{without} hotels in this area fit but publish no room count, so min_rooms or "
                "max_rooms leaves them out."
            )
        if not all_chains:
            notes.append(
                "Only Marriott, IHG and Sonesta were read, as the other chains give neither rooms "
                "nor an owner."
            )
        notes += [
            "operator_domain is the company part of the hotel's contact email. It can be the "
            "manager, the owner, a parent company or the hotel's own site. No chain names the "
            "operator itself.",
            "licence_holder is the company on the Florida lodging licence or the one that files "
            "the Texas hotel tax. It is the owner, a tenant or the operator, and often a company "
            "set up for one hotel.",
        ]
        if permits:
            notes.append(
                "In Texas licence_holder is null when the taxpayer is not an active company in the "
                "state's franchise tax list. permit_starts is the day this company began to file. "
                "With earlier_permit_at_address the hotel changed hands, and without one it can "
                "be new, renamed or at an address that is written in another way."
                + (
                    f" {private} places that carry or may carry the name of a private person are "
                    "left out."
                    if private
                    else ""
                )
            )
        missing = [
            crawl.chain
            for part in parts
            for crawl in part.crawls
            if not crawl.run and not crawl.unread
        ]
        if missing:
            notes.append(f"No recent list could be read for {', '.join(missing)}.")
        end = min(asked.offset + asked.limit, len(found))
        used = {str(source["url"]) for one in shown for source in cast(Any, one["sources"])}
        everything = [url for part in parts for crawl in part.crawls for url in crawl.urls]
        return AdapterResult(
            data={
                "hotels": cast("list[JsonValue]", shown),
                "hotels_found": len(found),
                "hotels_without_rooms_left_out": without,
                "chain_lists_with_holes": [gap.row() for gap in holes],
                "states_with_rooms_of_every_hotel": list(ROOM_REGISTERS),
                "states_with_the_company_of_every_hotel": list(OWNER_REGISTERS),
                "notes": cast("list[JsonValue]", notes),
            },
            source_urls=sorted(used) or [*everything, _HISTORY],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
            primitives=[self._found(one) for one in shown],
            license=(
                f"{_LICENSE} Florida lodging licences are a Florida public record. {_TEXAS_LICENSE}"
                f"{f' {MAP_LICENSE}' if mapped else ''}"
            ),
            partial=partial,
            attribution=f"All the Places; {_FLORIDA_PUBLISHER}; {_TEXAS_PUBLISHER}"
            + ("; OpenStreetMap contributors" if mapped else ""),
            cache_ttl_seconds=_TTL_SECONDS,
        )

    async def _name_owners(self, shown: Sequence[dict[str, JsonValue]]) -> None:
        """The permits hold only a number, so the names are read for the hotels that are shown."""
        nameless = [one for one in shown if one["permit_starts"] and not one["licence_holder"]]
        numbers = [str(one["licence_number"]).split("-")[0] for one in nameless]
        names = await texas_hotels(self._http).names(self._http, self._token, {*numbers})
        for one, number in zip(nameless, numbers, strict=True):
            if name := names.get(number):
                one["licence_holder"], one["licence_holder_office"] = name[0], name[1] or None

    async def _planned(self, asked: PlannedHotels) -> AdapterResult:
        found, urls, failed = await planned(
            self._http, self._token, asked, datetime.now(UTC).date()
        )
        shown = found[: asked.limit]
        notes = [
            "One row is one address with all its permits. A permit shows approval, or in New York "
            "and Seattle an application, and not that work has started or that the hotel is still "
            "to open. Check status_of_newest and the last date.",
            "rooms_or_units is read from the description or the unit count of the permit, which "
            "can include homes in the same building. The brand is seldom stated. Costs under "
            "100,000 dollars are placeholders and are left out.",
            "owner and builder are companies only. Los Angeles and Seattle name neither here, "
            "Austin names no owner and New York no builder.",
            "Only these five cities are read. Elsewhere, find the city's permits with "
            "open-data-finder and filter the description for hotel. In Texas hotels.search with "
            "permit_from also shows hotels that open soon.",
        ]
        if failed:
            notes.insert(0, f"These cities could not be read now: {', '.join(failed)}.")
        return AdapterResult(
            data={
                "hotels": cast("list[JsonValue]", shown),
                "hotels_found": len(found),
                "has_warnings": bool(failed),
                "notes": cast("list[JsonValue]", notes),
            },
            source_urls=urls,
            page=Page(total=len(found)),
            partial=bool(failed),
            primitives=[self._site(one) for one in shown],
            license="Building permits are public records of each city.",
            attribution="Open data of the cities of New York, Chicago, Los Angeles, Austin and "
            "Seattle",
        )

    def _site(self, one: dict[str, JsonValue]) -> Place:
        address = ", ".join(str(part) for part in (one["address"], one["city"], one["state"]))
        return Place(
            id=f"{self.provider_id}:permits:{address}",
            provider=self.provider_id,
            title=f"New hotel at {address}",
            name=address,
            address=address,
            place_type="planned hotel",
            url=str(one["permit_url"] or one["source_url"]),
            attributes=one,
        )

    def _found(self, one: dict[str, JsonValue]) -> Place:
        source = cast(Any, one["sources"])[0]
        parts = (one["street"], one["city"], one["state"], one["zip"])
        address = ", ".join(str(part) for part in parts if part)
        return Place(
            id=f"{self.provider_id}:hotel:{one['licence_number'] or address}",
            provider=self.provider_id,
            title=str(one["name"]),
            name=str(one["name"]),
            address=address,
            place_type=str(one["kind"]),
            url=str(one["website"] or source["url"]),
            updated_at=datetime.fromisoformat(f"{source['as_of']}T00:00:00+00:00")
            if source["as_of"]
            else None,
            attributes=one,
        )

    def _place(self, hotel: _Hotel) -> Place:
        row = _hotel_row(hotel)
        parts = (hotel.street, hotel.city, hotel.state, hotel.zip, hotel.country)
        return Place(
            id=f"{self.provider_id}:hotel:{hotel.id}",
            provider=self.provider_id,
            title=hotel.name,
            name=hotel.name,
            latitude=hotel.latitude,
            longitude=hotel.longitude,
            address=", ".join(part for part in parts if part),
            place_type="hotel",
            url=cast("str | None", row["website"] or row["web_page"]),
            updated_at=datetime.fromisoformat(f"{hotel.run[:10]}T00:00:00+00:00"),
            attributes=row,
        )

    async def _sample(self, name: str, crawler: str, runs: Sequence[str]) -> dict[str, JsonValue]:
        """Whether a chain gives emails, from the start of its newest file with enough hotels."""
        for run in runs[:_RECENT_RUNS]:
            result = await self._get(_file_url(run, crawler), f"0-{_SAMPLE_BYTES - 1}")
            if result is None:
                continue
            hotels = emails = 0
            for feature in _features(result.content[:_SAMPLE_BYTES], cut=True):
                hotels += 1
                emails += bool(feature["properties"].get("email"))
            if hotels >= _SAMPLE_HOTELS:
                return {
                    "chain": name,
                    "publishes_hotel_emails": emails > 0,
                    "hotels_checked": hotels,
                    "with_email": emails,
                    "crawl_date": run[:10],
                    "source_url": _file_url(run, crawler),
                }
        return {
            "chain": name,
            "publishes_hotel_emails": None,
            "hotels_checked": 0,
            "with_email": None,
            "crawl_date": None,
            "source_url": None,
        }

    async def _coverage(self, data: _Data, asked: ChainCoverage) -> AdapterResult:
        runs = tuple(await self._series())
        unread: list[str] = []

        async def one(chain: str, crawler: str) -> dict[str, JsonValue]:
            try:
                return await self._memory.remember(
                    f"sample {chain}", lambda: self._sample(chain, crawler, runs)
                )
            except UpstreamError:
                unread.append(chain)
                return await self._sample(chain, crawler, ())

        read = self._chains(data, asked.country)
        checked = await asyncio.gather(*(one(*pair) for pair in _SILENT.items()))
        notes = [
            *self._gaps(data, asked.country),
            "chains_read counts every hotel of the chain in the country. chains_checked reads "
            f"only the first {_SAMPLE_BYTES // 1_000_000} MB of a chain's file, in any country.",
            "with_domain_of_one_hotel is often that hotel's own website and names no operator.",
            "publishes_hotel_emails is null when none of the last "
            f"{_RECENT_RUNS} crawls could be read. Many chains block or fail the crawler.",
        ]
        if unread:
            notes.insert(0, f"These chains could not be checked now: {', '.join(sorted(unread))}.")
        if fresh := [str(row["chain"]) for row in checked if row["publishes_hotel_emails"]]:
            notes.append(
                f"{', '.join(fresh)} now publishes hotel emails. operators.search does not read "
                "them yet."
            )
        samples = [str(row["source_url"]) for row in checked if row["source_url"]]
        rows = [*read, *checked]
        return AdapterResult(
            data={
                "country": asked.country,
                "chains_read": cast("list[JsonValue]", read),
                "chains_checked": cast("list[JsonValue]", checked),
                "notes": cast("list[JsonValue]", notes),
            },
            source_urls=[
                *(url for crawl in data.crawls for url in crawl.urls),
                *samples,
                _HISTORY,
            ],
            page=Page(total=len(rows)),
            partial=data.partial or bool(unread),
            primitives=[
                Observation(
                    id=f"{self.provider_id}:chain:{row['chain']}",
                    provider=self.provider_id,
                    title=str(row["chain"]),
                    metric="hotels with a published email",
                    value=row["with_email"],
                    unit="hotels",
                    attributes=row,
                )
                for row in rows
            ],
            cache_ttl_seconds=_TTL_SECONDS,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    disk = DiskCache(settings.lakehouse_dir, "all-the-places", _DISK_DAYS)
    return [HotelOperatorsAdapter(http, settings.socrata_app_token, disk)]
