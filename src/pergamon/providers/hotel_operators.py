"""Which company runs a branded hotel, read from the contact email its chain publishes.

A brand rarely says who operates a franchised hotel. Marriott, IHG and Sonesta publish a contact
email for most hotels, and All the Places reads their hotel lists about once a week. A hotel that
writes from an operator's own domain shows who runs it. Webmail and brand addresses show nothing
and are counted apart. So every count here is a floor.

A crawl often stops early and is fine a week later, so the best of the last eight runs is read.
Only the domain of an email is kept.

One hotel can also be looked up by name. That search reads the lists of the other chains too, and
two state registers. Florida's lodging licences give the rooms and holder of every hotel. The hotel
tax permits of Texas give the company behind every hotel. See ``hotel_search``. New hotels come from
the building permits of large cities. See ``hotel_permits``.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Observation, Organization, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory
from pergamon.providers.florida_lodging import HOST as _FLORIDA_HOST
from pergamon.providers.florida_lodging import HOTELS, read_florida_lodging
from pergamon.providers.florida_lodging import PUBLISHER as _FLORIDA_PUBLISHER
from pergamon.providers.hotel_permits import PlannedHotels, planned
from pergamon.providers.hotel_search import (
    OWNER_REGISTERS,
    ROOM_REGISTERS,
    HotelSearch,
    Listing,
    find,
    florida_listing,
    phone_digits,
    texas_listing,
    words,
)
from pergamon.providers.store_locations import _choose
from pergamon.providers.texas_hotels import LICENSE as _TEXAS_LICENSE
from pergamon.providers.texas_hotels import PAGE as _TEXAS_PAGE
from pergamon.providers.texas_hotels import PUBLISHER as _TEXAS_PUBLISHER
from pergamon.providers.texas_hotels import may_be_a_person, texas_hotels

_LIST_HOST = "data.alltheplaces.xyz"
_FILE_HOST = "alltheplaces-data.openaddresses.io"
_HOSTS = (_LIST_HOST, _FILE_HOST)
_HISTORY = f"https://{_LIST_HOST}/runs/history.json"
_RUNS = f"https://{_FILE_HOST}/runs"
_PROVIDER = "All the Places"
_RECENT_RUNS = 8
_MAX_FILE_BYTES = 40_000_000
_TAIL_BYTES = 64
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


@dataclass(frozen=True, slots=True)
class _Crawl:
    """The file one chain was read from. Without a run there was none to read."""

    chain: str
    run: str = ""
    read_at: str | None = None
    whole: bool = False
    emails: bool = False

    @property
    def url(self) -> str:
        return _file_url(self.run, _CRAWLERS[self.chain])


@dataclass(frozen=True, slots=True)
class _Data:
    hotels: tuple[_Hotel, ...]
    crawls: tuple[_Crawl, ...]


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


def _hotel(feature: dict[str, Any], chain: str) -> _Hotel:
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


def _read_chain(content: bytes, chain: str, run: str, whole: bool) -> tuple[list[_Hotel], _Crawl]:
    hotels = {}
    for feature in _features(content, cut=not whole):
        hotel = _hotel(feature, chain)
        hotels[hotel.id] = hotel
    if not hotels or not any(hotel.country for hotel in hotels.values()):
        raise UpstreamError(f"{_PROVIDER} sent no readable hotels for {chain}")
    time = re.search(rb'"spider:collection_time": ?"([^"]+)"', content[:2_000])
    emails = any(hotel.kind != "none" for hotel in hotels.values())
    read_at = time[1].decode() if time else None
    return list(hotels.values()), _Crawl(chain, run, read_at, whole, emails)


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


def _hotel_row(hotel: _Hotel, run: str) -> dict[str, JsonValue]:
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
        "website": hotel.website,
        "latitude": hotel.latitude,
        "longitude": hotel.longitude,
        "crawl_date": run[:10],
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


class HotelOperatorsAdapter(SourceAdapter):
    provider_id = "hotel-operators"
    # The open data portals of Texas and the five cities are providers of their own.
    discovery_hosts = (*_HOSTS, _FLORIDA_HOST)

    def __init__(self, http: HttpGateway, token: str | None = None) -> None:
        super().__init__()
        self._http = http
        self._token = token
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
            return self._search(await self._hotels(), options)
        if isinstance(options, OperatorHotels):
            return self._list(await self._hotels(), options)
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

    async def _runs(self) -> tuple[str, ...]:
        """The newest runs first. The list is not in order."""
        result = await self._get(_HISTORY)
        rows = result.json() if result else None
        runs = {
            str(row.get("run_id"))
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and re.fullmatch(r"[\d-]{19}", str(row.get("run_id")))
        }
        if not runs:
            raise UpstreamError(f"{_PROVIDER} sent no readable list of runs")
        return tuple(sorted(runs, reverse=True)[:_RECENT_RUNS])

    async def _size(self, run: str, crawler: str) -> tuple[int, bool]:
        """How large a file is and whether it has its closing bracket."""
        result = await self._get(_file_url(run, crawler), f"-{_TAIL_BYTES}")
        if result is None:
            return 0, False
        total = result.header("content-range") or ""
        size = int(total.rpartition("/")[2]) if re.search(r"/\d+$", total) else len(result.content)
        return size, result.content.rstrip().endswith(b"]}")

    async def _chain(self, chain: str, runs: Sequence[str]) -> tuple[list[_Hotel], _Crawl]:
        """The newest whole file. One that is far smaller than usual was cut short."""
        crawler = _CRAWLERS[chain]
        found = await asyncio.gather(*(self._size(run, crawler) for run in runs))
        sizes = [size if whole else 0 for size, whole in found]
        at = _choose(sizes)
        at = _choose([size for size, _ in found]) if at is None else at
        if at is None:
            return [], _Crawl(chain)
        result = await self._get(_file_url(runs[at], crawler))
        if result is None:
            raise UpstreamError(f"{_PROVIDER} removed the {chain} file during the read. Try again")
        return await asyncio.to_thread(
            _read_chain, result.content, chain, runs[at], bool(sizes[at])
        )

    async def _hotels(self) -> _Data:
        async def build() -> _Data:
            runs = await self._runs()
            hotels: list[_Hotel] = []
            crawls = []
            for chain in _CHAINS:  # One after another, so only one file is held at a time.
                read, crawl = await self._chain(chain, runs)
                hotels += read
                crawls.append(crawl)
            free_memory()
            if not any(crawl.emails for crawl in crawls):
                raise UpstreamError(f"{_PROVIDER} no longer sends hotel emails that can be read")
            return _Data(tuple(hotels), tuple(crawls))

        return await self._memory.remember("hotels", build)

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
        notes = []
        here = [hotel.state.casefold() for hotel in data.hotels if hotel.country == country]
        if not here:
            notes.append(f"These chains list no hotel in {country}. Check the country code.")
        elif state and state.casefold() not in here:
            names = ", ".join(
                sorted({hotel.state for hotel in data.hotels if hotel.country == country})[:60]
            )
            notes.append(f"These chains list no hotel in {state}. Regions as published: {names}.")
        for crawl in data.crawls:
            if not crawl.run:
                notes.append(
                    f"No crawl of {crawl.chain} in the last {_RECENT_RUNS} runs has a file, so "
                    "its hotels are missing."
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
            source_urls=[*(crawl.url for crawl in data.crawls if crawl.run), _HISTORY],
            page=page,
            primitives=primitives,
            cache_ttl_seconds=_TTL_SECONDS,
        )

    def _organization(self, row: dict[str, JsonValue], data: _Data) -> Organization:
        domain = str(row["operator_domain"])
        return Organization(
            id=f"{self.provider_id}:operator:{domain}",
            provider=self.provider_id,
            title=domain,
            name=domain,
            summary=f"At least {row['hotels']} branded hotels use an email on {domain}.",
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
            self._seen(here),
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
            self._seen(here),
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
        runs = {crawl.chain: crawl.run for crawl in data.crawls}
        places: list[Primitive] = [self._place(hotel, runs[hotel.chain]) for hotel in shown]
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
                "hotels": [_hotel_row(hotel, runs[hotel.chain]) for hotel in shown],
            },
            notes,
            [*(self._organization(row, data) for row in operators), *places],
            Page(total=len(listed), next_cursor=str(end) if shown and end < len(listed) else None),
        )

    @staticmethod
    def _seen(hotels: Sequence[_Hotel]) -> str:
        shown = sum(hotel.kind == "operator" for hotel in hotels)
        return (
            f"The three chains list {len(hotels):,} hotels in this country and {shown:,} of them "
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

        async def build() -> _Data:
            runs = await self._runs()
            hotels: list[_Hotel] = []
            crawls = []
            for chain in _SILENT:
                try:
                    read, crawl = await self._chain(chain, runs)
                except UpstreamError:
                    read, crawl = [], _Crawl(chain)
                hotels += (hotel for hotel in read if hotel.country == "US")
                crawls.append(crawl)
            free_memory()
            return _Data(tuple(hotels), tuple(crawls))

        return await self._memory.remember("quiet", build)

    async def _find(self, asked: HotelSearch) -> AdapterResult:
        data = await self._hotels()
        # The other chains give no rooms and no owner, so only a register can add those.
        licensed = asked.state is None or asked.state in ROOM_REGISTERS
        taxed = asked.state in (None, "TX")
        quiet = None
        if licensed or taxed or not (asked.min_rooms or asked.max_rooms or asked.owner):
            quiet = await self._quiet()
        parts = [part for part in (data, quiet) if part]
        listings = []
        for part in parts:
            urls = {crawl.chain: (crawl.url, crawl.run[:10]) for crawl in part.crawls if crawl.run}
            listings += [
                Listing(
                    source=f"{hotel.chain} hotel list read by {_PROVIDER}",
                    source_url=urls[hotel.chain][0],
                    as_of=urls[hotel.chain][1],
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
                for hotel in part.hotels
                if hotel.country == "US"
            ]
        notes = []
        if licensed:
            register = await read_florida_lodging(self._http)
            listings += [
                florida_listing(lodging, register.updated)
                for lodging in register.licenses
                if lodging.rank in HOTELS
            ]
        texas = texas_hotels(self._http)
        private = 0
        if taxed:
            try:
                permits = await texas.permits(self._http, self._token)
            except UpstreamError:
                if asked.state:
                    raise
                taxed = False
                notes.append("The hotel tax permits of Texas could not be read now.")
        if taxed:
            private = permits.private
            owned: dict[str, tuple[str, str]] = {}
            try:
                if asked.owner:
                    owned = await texas.owned_by(self._http, self._token, words(asked.owner))
            except (UpstreamError, InvalidOptions) as error:
                if asked.state:
                    raise
                notes.append(f"Hotels in Texas are not in this answer. {error.message}.")
            for permit in permits.permits:
                one = texas_listing(permit, permits.updated, _TEXAS_PAGE)
                one.holder, one.holder_place = owned.get(permit.taxpayer, ("", ""))
                listings.append(one)
        found, without = find(listings, asked)
        shown = found[asked.offset : asked.offset + asked.limit]
        try:
            await self._name_owners(shown)
        except UpstreamError:
            notes.append(
                "Texas did not give the names of the taxpayers now, so licence_holder is empty for "
                "some hotels there."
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
        notes.append(rooms_note)
        if without:
            notes.append(
                f"{without} hotels in this area fit but publish no room count, so min_rooms or "
                "max_rooms leaves them out."
            )
        if quiet is None:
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
        if taxed:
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
        missing = [crawl.chain for part in parts for crawl in part.crawls if not crawl.run]
        if missing:
            notes.append(f"No recent list could be read for {', '.join(missing)}.")
        end = min(asked.offset + asked.limit, len(found))
        used = {str(source["url"]) for one in shown for source in cast(Any, one["sources"])}
        everything = [crawl.url for part in parts for crawl in part.crawls if crawl.run]
        return AdapterResult(
            data={
                "hotels": cast("list[JsonValue]", shown),
                "hotels_found": len(found),
                "hotels_without_rooms_left_out": without,
                "states_with_rooms_of_every_hotel": list(ROOM_REGISTERS),
                "states_with_the_company_of_every_hotel": list(OWNER_REGISTERS),
                "notes": cast("list[JsonValue]", notes),
            },
            source_urls=sorted(used) or [*everything, _HISTORY],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
            primitives=[self._found(one) for one in shown],
            license=(
                f"{_LICENSE} Florida lodging licences are a Florida public record. {_TEXAS_LICENSE}"
            ),
            attribution=f"All the Places; {_FLORIDA_PUBLISHER}; {_TEXAS_PUBLISHER}",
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

    def _place(self, hotel: _Hotel, run: str) -> Place:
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
            url=hotel.website,
            updated_at=datetime.fromisoformat(f"{run[:10]}T00:00:00+00:00"),
            attributes=_hotel_row(hotel, run),
        )

    async def _sample(self, name: str, crawler: str, runs: Sequence[str]) -> dict[str, JsonValue]:
        """Whether a chain gives emails, from the start of its newest file with enough hotels."""
        for run in runs:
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
        async def build() -> list[dict[str, JsonValue]]:
            runs = await self._runs()
            rows = await asyncio.gather(*(self._sample(*pair, runs) for pair in _SILENT.items()))
            return list(rows)

        read = self._chains(data, asked.country)
        checked = await self._memory.remember("samples", build)
        notes = [
            *self._gaps(data, asked.country),
            "chains_read counts every hotel of the chain in the country. chains_checked reads "
            f"only the first {_SAMPLE_BYTES // 1_000_000} MB of a chain's file, in any country.",
            "with_domain_of_one_hotel is often that hotel's own website and names no operator.",
            "publishes_hotel_emails is null when none of the last "
            f"{_RECENT_RUNS} crawls could be read. Many chains block or fail the crawler.",
        ]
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
                *(crawl.url for crawl in data.crawls if crawl.run),
                *samples,
                _HISTORY,
            ],
            page=Page(total=len(rows)),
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
    return [HotelOperatorsAdapter(http, settings.socrata_app_token)]
