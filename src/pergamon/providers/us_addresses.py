"""Clean spelling, map point and areas of a US business address, from the Census Geocoder.

The Census Geocoder places a street address on the Census Bureau's street map, then lists every
area that contains the point. Each call here sends one address or one point. The batch upload of
the same site is not used.

The site does not say how well an address fits. This module compares the matched address with what
was typed and lists each difference. Internal numbers of the map are left out.
"""

from __future__ import annotations

import asyncio
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HOST = "geocoding.geo.census.gov"
_HOME = f"https://{HOST}/geocoder/"
_MAP = {"benchmark": "Public_AR_Current", "vintage": "Current_Current", "layers": "all"}
# A normal answer takes under two seconds and one with many places takes nine. Now and then one
# never comes, and a second try works.
_TIMEOUT_SECONDS = 12.0
_CACHE_SECONDS = 86_400
# The publisher refuses longer text.
_MAX_TEXT = 100
# The publisher returns no more matches than this and does not say that it stopped.
_MOST_MATCHES = 50
_LISTED = 10
_SQUARE_METERS_PER_MILE = 2_589_988.11
_SAME_PLACE_MILES = 0.1

_STATES = {
    **US_STATES,
    "puerto rico": "PR",
    "guam": "GU",
    "american samoa": "AS",
    "northern mariana islands": "MP",
    "us virgin islands": "VI",
    "virgin islands": "VI",
    # Older short forms, such as Los Angeles, Calif.
    **dict(
        pair.split("=")
        for pair in (
            "ala=AL,ariz=AZ,ark=AR,calif=CA,colo=CO,conn=CT,fla=FL,ill=IL,ind=IN,kan=KS,mass=MA,"
            "mich=MI,minn=MN,miss=MS,neb=NE,nev=NV,okla=OK,ore=OR,penn=PA,tenn=TN,tex=TX,wash=WA,"
            "wis=WI,wyo=WY"
        ).split(",")
    ),
}
_CODES = frozenset(_STATES.values())
_STATE_END = re.compile(
    rf"(?:^|[\s,])({'|'.join(sorted([*_STATES, *_CODES], key=len, reverse=True))})[\s,]*$",
    re.IGNORECASE,
)
_ZIP_END = re.compile(r"[\s,](\d{5})(?:-?\d{4})?[\s,]*$")
_COUNTRY_END = re.compile(r"[\s,]+(?:usa?|united states(?: of america)?)[\s,]*$")
_NYC = re.compile(r"\bnyc\b|\bnew york city\b")
# The map knows NYC and SF, and finds LA only beside a ZIP Code.
_CALIFORNIA = {"la": "Los Angeles", "sf": "San Francisco"}
_CALIFORNIA_CITY = re.compile(r"\b(la|sf)\b(?=[\s,]+(?:ca|calif|california)\b)", re.IGNORECASE)
_UNIT_NAMES = (
    r"(?:suite|ste|unit|apartment|apt|room|rm|floor|building|bldg|space|office|trailer|trlr|"
    r"hangar|level|lot)s?|spc|ofc"
)
_UNIT_CODE = r"(?:[a-z]{0,2}\d[\w-]*|[a-z](?:-\w+)?|ph)\b"
_UNIT = re.compile(
    # Suite 3300, Ste. A-1, Suites 100 & 200
    rf"\b(?:{_UNIT_NAMES})(?:\b|(?=\d))[\s.:#-]*(?:no\b[\s.]*)?{_UNIT_CODE}"
    rf"(?:\s*(?:&|/|-|and\b|to\b)\s*{_UNIT_CODE})*"
    # FL 33 is a floor, and FL 33131 is Florida with a ZIP Code.
    r"|\bfl\b[\s.#]*\d{1,3}(?:st|nd|rd|th)?\b"
    r"|\b\d+(?:st|nd|rd|th)\s+(?:(?:floor|level)\b|fl\b(?!\s*(?:\d{5}|$)))"
    r"|\b(?:ground|main|lower|upper|top|first|second|third|fourth|fifth|sixth|seventh|eighth|"
    r"ninth|tenth|eleventh|twelfth)\s+(?:floor|level)\b"
    r"|\b(?:basement|bsmt|lobby|lbby|mezzanine)\b|\b(?:penthouse|ph)\b(?:[\s-]*\d+)?"
    r"|#\s*\w[\w-]*",
    re.IGNORECASE,
)
_NOT_A_CODE = re.compile(rf"{_UNIT_NAMES}|fl|no|and|to")
_APARTMENT = re.compile(r"\bapts?\b|\bapartments?\b", re.IGNORECASE)
_BOX = re.compile(
    r"\b(?:(?:po|p o|post office) ?box|pmb|(?:rr|hc|rural route) ?\d+,? box)\b[\s#]*[\w-]*"
)
# A building number such as 350, 37-11, 123A or N112W16298, and not a street such as 5th.
_BUILDING = re.compile(r"(?!\d+(?:st|nd|rd|th)$)[a-z]?\d[\w-]*")
_ORDINAL = re.compile(r"(\d+)(?:st|nd|rd|th)")
_ROADS = {"cr": "county road ", "sr": "state route ", "us": "us highway "}
_ROAD = re.compile(r"\b(cr|sr|us)[\s-]*(?=\d{1,4}\b)")
# One spelling for each word that people and the map write in more than one way.
_SHORT = dict(
    pair.split("=")
    for pair in (
        "street=st,str=st,saint=st,avenue=ave,av=ave,road=rd,boulevard=blvd,drive=dr,"
        "lane=ln,court=ct,place=pl,parkway=pkwy,pky=pkwy,highway=hwy,square=sq,terrace=ter,"
        "circle=cir,plaza=plz,turnpike=tpke,expressway=expy,freeway=fwy,trail=trl,center=ctr,"
        "centre=ctr,heights=hts,calle=cll,fort=ft,mount=mt,north=n,south=s,east=e,west=w,"
        "northeast=ne,northwest=nw,southeast=se,southwest=sw,alley=aly,route=rte,county=co,"
        "point=pt,cove=cv,crossing=xing,ridge=rdg,crescent=cres,causeway=cswy,junction=jct,"
        "landing=lndg,station=sta,extension=ext,estate=est,estates=ests,garden=gdn,gardens=gdn,"
        "gdns=gdn,grove=grv,harbor=hbr,hill=hl,hills=hls,island=is,lake=lk,lakes=lks,manor=mnr,"
        "meadow=mdw,meadows=mdws,mill=ml,mills=mls,mountain=mtn,port=prt,river=riv,shore=shr,"
        "shores=shrs,spring=spg,springs=spgs,summit=smt,trace=trce,valley=vly,view=vw,"
        "village=vlg,vista=vis,bridge=brg,brook=brk,bypass=byp,canyon=cyn,common=cmn,"
        "commons=cmns,corner=cor,corners=cors,creek=crk,field=fld,fields=flds,forest=frst,"
        "gateway=gtwy,glen=gln,green=grn,knoll=knl,orchard=orch,plains=plns,viaduct=via,"
        "avenida=ave,avda=ave,carretera=carr,urbanizacion=urb,doctor=dr,junior=jr,"
        "basement=bsmt,lobby=lbby,penthouse=ph,one=1,two=2,three=3,four=4,five=5,"
        "six=6,seven=7,eight=8,nine=9,ten=10,first=1st,second=2nd,third=3rd,fourth=4th,"
        "fifth=5th,sixth=6th,seventh=7th,eighth=8th,ninth=9th,tenth=10th,eleventh=11th,"
        "twelfth=12th"
    ).split(",")
)
_JOINS = frozenset({"and", "at"})
_DIRECTIONS = frozenset({"n", "s", "e", "w", "ne", "nw", "se", "sw"})
_PARTS = {
    "preQualifier": "word_before",
    "preDirection": "direction_before",
    "preType": "type_before",
    "streetName": "name",
    "suffixType": "type",
    "suffixDirection": "direction_after",
    "suffixQualifier": "word_after",
}
# Map layers without their year, in the order of the answer. Any other layer is in other_areas.
_LAYERS = {
    "States": "state",
    "Counties": "county",
    "Incorporated Places": "city",
    "Census Designated Places": "city",
    "Consolidated Cities": "consolidated_city",
    "County Subdivisions": "county_subdivision",
    "Metropolitan Statistical Areas": "metro_area",
    "Micropolitan Statistical Areas": "metro_area",
    "Metropolitan Divisions": "metro_division",
    "Combined Statistical Areas": "combined_metro_area",
    "Congressional Districts": "congressional_district",
    "State Legislative Districts - Upper": "state_senate_district",
    "State Legislative Districts - Lower": "state_house_district",
    "Unified School Districts": "school_districts",
    "Elementary School Districts": "school_districts",
    "Secondary School Districts": "school_districts",
    "Census Tracts": "census_tract",
    "Census Block Groups": "census_block_group",
    "Blocks": "census_block",
    "ZIP Code Tabulation Areas": "zip_area",
    "Urban Areas": "urban_area",
    "Public Use Microdata Areas": "public_use_microdata_area",
    "Census Divisions": "census_division",
    "Census Regions": "census_region",
}
_ORDER = tuple(dict.fromkeys(_LAYERS.values()))
_YEAR = re.compile(r"^\d+(?:st|nd|rd|th)? (?:Census )?")
_KINDS = {
    "Incorporated Places": "city, town or village with its own government",
    "Census Designated Places": "community that the Census Bureau maps, without a city government",
    "Metropolitan Statistical Areas": "metro area",
    "Micropolitan Statistical Areas": "micro area, around a town of 10,000 to 50,000 people",
}
# Connecticut's former counties. The 2020 block numbers still start with them.
_OLD_COUNTIES = {
    "09001": "Fairfield County",
    "09003": "Hartford County",
    "09005": "Litchfield County",
    "09007": "Middlesex County",
    "09009": "New Haven County",
    "09011": "New London County",
    "09013": "Tolland County",
    "09015": "Windham County",
}
_AREA_NOTE = (
    "areas.city is the city whose limits hold the point, which can differ from the city in the "
    "mailing address. zip_area is the Census Bureau's estimate of a ZIP Code, so use the ZIP in "
    "the address. Area lines are for statistics, not legal proof. Your own sales territories are "
    "not in this source. Compare the state, county or metro area with your list."
)
_MATCH_NOTE = (
    "A match means the number fits the range of numbers on that block. It does not prove that a "
    "building or a company is there. The point is an estimate along the street, not the front "
    "door. Suites and building names are not checked. "
)
_PRIVACY = "Send business addresses only, never a person's home address. "
_NO_MATCH = (
    "Common reasons are a new building, a campus or private road, a renumbered street, a "
    "misspelled street or a business area with few numbers on the map. The Census Bureau also "
    "holds back a block with a single address. No match does not prove that the address is wrong. "
    "Check the spelling, or try the street's other name, such as Avenue of the Americas for 6th "
    "Avenue. If you know the map point, use coordinates.lookup."
)

Facts = dict[str, JsonValue]


def _today() -> date:
    return datetime.now(UTC).date()


def _one_line(value: Any) -> Any:
    """A pasted address with line breaks becomes one line."""
    return ", ".join(filter(None, (line.strip(" ,") for line in value.splitlines())))


class AddressMatch(BaseModel, extra="forbid", str_strip_whitespace=True):
    address: str | None = Field(
        default=None,
        min_length=3,
        max_length=_MAX_TEXT,
        description=(
            "One business address on one line, such as 350 5th Ave, New York, NY 10118. Include "
            "the building number and the city and state or the ZIP Code. Do not send a person's "
            "home address."
        ),
    )
    street: str | None = Field(
        default=None,
        min_length=3,
        max_length=_MAX_TEXT,
        description=(
            "Building number and street, such as 350 5th Ave. Use it in place of address, with "
            "zip or with city and state."
        ),
    )
    city: str | None = Field(default=None, min_length=2, max_length=60, description="City.")
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="State or territory as a name or two letters, such as New York or NY.",
    )
    zip: str | None = Field(
        default=None, max_length=10, description="ZIP Code, such as 10118 or 10118-0110."
    )
    urbanization: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Puerto Rico only. The urbanization, with street and city.",
    )
    compare_with: str | None = Field(
        default=None,
        min_length=3,
        max_length=_MAX_TEXT,
        description=(
            "A second business address on one line. The answer says whether both are the same "
            "place and how far apart they are."
        ),
    )

    @field_validator("address", "compare_with", mode="before")
    @classmethod
    def _joined(cls, value: Any) -> Any:
        return _one_line(value) if isinstance(value, str) else value

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _state(value)
        if not code:
            raise ValueError("Use a US state or territory such as New York or NY")
        return code

    @field_validator("zip", mode="before")
    @classmethod
    def _five_digits(cls, value: Any) -> Any:
        if value is None:
            return None
        # A spreadsheet drops the first zero of a New England ZIP Code.
        found = re.fullmatch(r"(\d{4,5})(?:-\d{4})?", str(value).strip())
        if not found:
            raise ValueError("Use a ZIP Code such as 10118 or 10118-0110")
        return found[1].zfill(5)

    @model_validator(mode="after")
    def _one_way(self) -> AddressMatch:
        if bool(self.address) == bool(self.street):
            raise ValueError("Give either address on one line or street with its city")
        if self.address and (self.city or self.state or self.zip or self.urbanization):
            raise ValueError("Put the whole address in address, or use street in its place")
        if self.urbanization and (not self.city or self.state not in (None, "PR")):
            raise ValueError("urbanization needs street and city in Puerto Rico")
        if self.street and not (self.zip or self.urbanization or (self.city and self.state)):
            raise ValueError("street needs zip, or city and state")
        return self


class CoordinatesLookup(BaseModel, extra="forbid"):
    latitude: float = Field(
        ge=-90,
        le=90,
        allow_inf_nan=False,
        description="Degrees north, such as 40.7479 for New York.",
    )
    longitude: float = Field(
        ge=-180,
        le=180,
        allow_inf_nan=False,
        description="Degrees east. It is negative in the states, such as -73.9851 for New York.",
    )


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[.']", "", plain)


def _state(text: str) -> str | None:
    name = _fold(text)
    return name.upper() if name.upper() in _CODES else _STATES.get(name)


def _words(text: str) -> list[str]:
    """Words in one spelling. A number such as 37-11 stays one word."""
    return [_SHORT.get(word, word) for word in re.findall(r"\d+-\d+\w*|[a-z0-9]+", _fold(text))]


def _key(word: str) -> str:
    """The Queens number 37-11 equals 3711, 34 St equals 34th St, and a route is a highway."""
    word = _ORDINAL.sub(r"\1", word.replace("-", ""))
    return "hwy" if word == "rte" else word


def _missing(words: Sequence[str], other: Sequence[str]) -> list[str]:
    """Words that the other side lacks. LaSalle and La Salle are equal."""
    left = Counter(map(_key, other))
    joined = {one + two for one, two in zip(other, other[1:], strict=False)}
    split = {
        word
        for one, two in zip(words, words[1:], strict=False)
        if (one + two).isalpha() and one + two in other
        for word in (one, two)
    }
    found = []
    for word in words:
        if left[_key(word)]:
            left[_key(word)] -= 1
        elif word not in split and not (word.isalpha() and word in joined):
            found.append(word)
    return found


def _listed(words: Sequence[str]) -> str:
    return ", ".join(dict.fromkeys(words)).upper()


def _numbered(words: Sequence[str]) -> bool:
    return any(_BUILDING.fullmatch(word) for word in words)


def _is_unit(text: str, found: re.Match[str]) -> bool:
    """In Chrysler Building 405 Lexington Ave, 405 is the street number and not a unit."""
    after = text[found.end() :].lstrip()
    return after[:1] in ("", ",") or _numbered(_words(text[: found.start()]) + _words(after)[:1])


def _unit_codes(units: Sequence[str]) -> set[tuple[str, str]]:
    """What sets units apart. Suite 3300, Ste. 3300 and #3300 are equal, Floor 3300 is not."""
    codes = set()
    for unit in units:
        words = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", _fold(unit))
        kind = "building" if re.search(r"building|bldg", _fold(unit)) else ""
        kind = "floor" if {"fl", "floor", "floors", "level"} & {*words} else kind
        for word in words:
            if not _NOT_A_CODE.fullmatch(word):
                codes.add((kind, _key(_SHORT.get(word, word))))
    return codes


def _spelled(text: str) -> str:
    return _CALIFORNIA_CITY.sub(lambda city: _CALIFORNIA[city[1].lower()], text)


class _Typed:
    """What a person typed, split into the parts that can differ from the match."""

    def __init__(self, text: str, urbanization: str | None = None) -> None:
        found = [unit for unit in _UNIT.finditer(text) if _is_unit(text, unit)]
        self.units = [unit.group().strip() for unit in found]
        self.unit = ", ".join(self.units) or None
        for unit in reversed(found):
            text = f"{text[: unit.start()]} {text[unit.end() :]}"
        rest = _NYC.sub("new york", _COUNTRY_END.sub("", _fold(text)))
        rest = _ROAD.sub(lambda road: _ROADS[road[1]], rest)
        self.is_box = bool(_BOX.search(rest))
        rest = _BOX.sub(" ", rest)
        zip_code = _ZIP_END.search(rest)
        rest = rest[: zip_code.start()] if zip_code else rest
        state = _STATE_END.search(rest)
        self.state_text = state[1] if state else ""
        self.state = _state(self.state_text)
        if state:
            rest = rest[: state.start(1)].rstrip()
        self.comma_before_state = rest.endswith(",")
        if state and not zip_code and (zip_code := _ZIP_END.search(rest)):
            rest = rest[: zip_code.start()]
        self.zip = zip_code[1] if zip_code else None
        pieces = [words for piece in rest.split(",") if (words := _words(piece))]
        self.pieces = [words for words in pieces if words[0] != "urb"]
        self.urbanization = _words(urbanization or "") or next(
            (words[1:] for words in pieces if words[0] == "urb"), []
        )

    @property
    def numbered(self) -> bool:
        return any(map(_numbered, self.pieces))

    @property
    def names_no_town(self) -> bool:
        """Such as 100 Main St, TX, which can fit more places than the publisher returns."""
        return not self.zip and bool(self.pieces) and _numbered(self.pieces[-1])

    def is_end_of_range(self, number: str) -> bool:
        """Whether the number is one end of a typed range such as 350-360."""
        ranges = (word.split("-") for words in self.pieces for word in words if "-" in word)
        return any(
            number in ends and all(map(str.isdigit, ends)) and int(ends[0]) < int(ends[-1])
            for ends in ranges
        )

    def _street_and_towns(self, on_map: list[str], town: list[str]) -> tuple[list[str], Any]:
        """The typed street words and the typed towns."""
        shared = [len({*map(_key, words)} & {*map(_key, on_map)}) for words in self.pieces]
        at = shared.index(max(shared)) if shared else 0
        street = [*self.pieces[at]] if shared else []
        after = self.pieces[at + 1 :]
        towns = [words for words in after if not set(words) <= _DIRECTIONS]
        # Without commas the town ends the street words.
        for start in range(1, len(street)):
            if not towns and "".join(street[start:]) == "".join(town):
                street, towns = street[:start], [town]
        street += [word for words in after if set(words) <= _DIRECTIONS for word in words]
        number = _key(on_map[0])
        if _numbered(on_map[:1]) and number in (keys := [_key(word) for word in street]):
            # A building name can stand before the number.
            name = street[: keys.index(number)]
            if not set(name) <= _DIRECTIONS and not any(map(str.isdigit, "".join(name))):
                street = street[len(name) :]
        return street, towns

    def differences(self, street: str, parts: Facts) -> list[str]:
        """Each way that a matched address differs from what was typed."""
        city, state, zip_code = (str(parts.get(key) or "") for key in ("city", "state", "zip"))
        on_map, town = _words(street), _words(city)
        typed, towns = self._street_and_towns(on_map, town)
        # Washington can end an address as a city, NE as a direction and Ct as a street type.
        end, is_state = _words(self.state_text), bool(self.state)
        if end and not towns:
            if set(end) <= set(on_map) and not (self.comma_before_state and self.state == state):
                typed, is_state = typed + end, False
            elif end == town:
                towns, is_state = [end], False
        if self.is_end_of_range(on_map[0]):
            typed = [on_map[0] if "-" in word else word for word in typed]
        found: list[str] = []
        if _numbered(on_map[:1]) and not self.numbered:
            found.append("You did not type a building number, such as 350 5th Ave.")
        if added := _missing(on_map, typed):
            found.append(f"The map has {street}. You did not type {_listed(added)}.")
        unused = _missing([word for word in typed if word not in _JOINS], on_map)
        if unused:
            found.append(f"The match does not use {_listed(unused)}.")
        urbanization = str(parts.get("urb") or "")
        typed_urb = " ".join(self.urbanization).upper()
        if self.urbanization and not urbanization:
            found.append(
                f"The match names no urbanization. You typed {typed_urb}. To check it, use "
                "street, urbanization and city."
            )
        elif set(_missing(self.urbanization, _words(urbanization))) - {"urb"}:
            found.append(f"The urbanization is {urbanization}, not {typed_urb}.")
        if towns and "".join(town) not in map("".join, towns):
            found.append(f"The mailing city is {city}, not {' '.join(towns[-1]).upper()}.")
        elif not towns and not self.zip:
            found.append(f"The map chose {city}, {state}. You did not type that city.")
        if is_state and self.state != state:
            found.append(f"The mailing state is {state}, not {self.state}.")
        if self.zip and self.zip != zip_code:
            found.append(f"The ZIP Code is {zip_code or 'not given'}, not {self.zip}.")
        return found

    def no_match(self) -> str:
        if self.is_box and not self.numbered:
            return (
                "No match. A PO box or rural route box is not a place on the street map. Use the "
                "company's street address."
            )
        if not self.numbered:
            return "No match. The address needs a building number, such as 350 5th Ave."
        if not self.zip and not self.state:
            return "No match. Add the city and state or the ZIP Code. Only US addresses are held."
        return f"No match on the current map. {_NO_MATCH}"


def _number(value: JsonValue) -> float | None:
    try:
        return float(str(value))
    except ValueError:
        return None


def _area(layer: str, record: Facts) -> Facts:
    """The useful facts of one area."""
    name, code = str(record["NAME"]), str(record["GEOID"])
    area: Facts = {"name": name, "code": code}
    if record.get("STUSAB"):
        area["abbreviation"] = record["STUSAB"]
    if layer in _KINDS:
        area["kind"] = _KINDS[layer]
    if record.get("CBSAPCI") == "Y":
        area["main_city_of_metro_area"] = True
    if record.get("HIGRADE"):
        area["grades"] = f"{record.get('LOGRADE')} to {record['HIGRADE']}"
    if congress := _number(record.get("CDSESSN")):
        start = 1787 + 2 * int(congress)
        area["congress"] = int(congress)
        area["term"] = f"January {start} to January {start + 2}"
    if record.get("LSY"):
        area["map_year"] = record["LSY"]
    if record.get("UR"):
        area["urban_or_rural"] = "urban" if record["UR"] == "U" else "rural"
    if record.get("LWBLKTYP") == "W":
        area["open_water"] = True
    for field, label in (("AREALAND", "land_square_miles"), ("AREAWATER", "water_square_miles")):
        size = _number(record.get(field))
        if size is not None:
            area[label] = round(size / _SQUARE_METERS_PER_MILE, 3)
    for field, label in (("CENTLAT", "center_latitude"), ("CENTLON", "center_longitude")):
        area[label] = _number(record.get(field))
    for field, value in record.items():
        if field.endswith("NS") and value:
            area["gnis_id"] = value
    return area


def _areas(layers: Facts) -> Facts:
    found: Facts = {}
    schools: list[JsonValue] = []
    others: list[JsonValue] = []
    for title, records in layers.items():
        layer = _YEAR.sub("", title)
        for item in as_list(records):
            area, key = _area(layer, as_object(item)), _LAYERS.get(layer)
            if key == "school_districts":
                schools.append(area)
            elif key and key not in found:
                found[key] = area
            else:
                others.append({"type": title, **area})
    if schools:
        found["school_districts"] = schools
    ordered: Facts = {key: found[key] for key in _ORDER if key in found}
    if "congressional_district" in ordered and "state" in ordered:
        district = as_object(ordered["congressional_district"])
        number = str(district["code"])[2:]
        seat = "AL" if number in ("00", "98") else number.lstrip("0")
        district["short_name"] = f"{as_object(ordered['state']).get('abbreviation')}-{seat}"
    old_county = _OLD_COUNTIES.get(_code(ordered, "census_block")[:5])
    if old_county and "county" in ordered:
        as_object(ordered["county"])["former_county"] = old_county
    if others:
        ordered["other_areas"] = others
    return ordered


def _code(areas: Facts, key: str) -> str:
    return str(as_object(areas.get(key) or {}).get("code") or "")


def _name(areas: Facts, key: str) -> str | None:
    name = as_object(areas.get(key) or {}).get("name")
    return str(name) if name else None


def _not_inside(areas: Facts) -> list[JsonValue]:
    """Why an area that people ask for is missing."""
    reasons: list[JsonValue] = []
    if as_object(areas.get("census_block") or {}).get("open_water"):
        reasons.append("The point is in open water.")
    if "city" not in areas:
        # A part numbered 00000 is water that belongs to no town.
        undefined = _code(areas, "county_subdivision").endswith("00000")
        part = None if undefined else _name(areas, "county_subdivision")
        reasons.append(
            "No city contains the point. It is outside city limits"
            + (f", in the county part named {part}." if part else ".")
        )
    if "metro_area" not in areas:
        reasons.append("No metro or micro area contains the point.")
    if "school_districts" not in areas:
        reasons.append("The map has no school district at the point.")
    return reasons


def _district_note(places: Sequence[Facts]) -> str:
    """Says so while the map already shows the districts of the next Congress."""
    for areas in places:
        congress = as_object(areas.get("congressional_district") or {}).get("congress")
        if isinstance(congress, int) and _today() < date(1787 + 2 * congress, 1, 3):
            return (
                f"The congressional district is the one for Congress {congress}, which starts on "
                f"3 January {1787 + 2 * congress}. Some states redrew their lines, so the member "
                "in office before then can have another district number. "
            )
    return ""


def _connecticut_note(places: Sequence[Facts]) -> str:
    if any("former_county" in as_object(areas.get("county") or {}) for areas in places):
        return (
            "The Census Bureau replaced Connecticut's counties with planning regions. "
            "former_county is the old county. "
        )
    return ""


def _miles(one: Facts, other: Facts) -> float:
    lat1, lon1, lat2, lon2 = (
        math.radians(float(str(place[key])))
        for place in (one, other)
        for key in ("latitude", "longitude")
    )
    half = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 3958.8 * math.asin(math.sqrt(half))


def _row(match: Facts, typed: _Typed, *, with_areas: bool) -> Facts:
    parts = as_object(match["addressComponents"])
    point = as_object(match["coordinates"])
    line = as_object(match.get("tigerLine") or {})
    address = str(match["matchedAddress"])
    street = address.split(",")[0]
    differences = typed.differences(street, parts)
    areas = _areas(as_object(match["geographies"])) if with_areas else {}
    row: Facts = {
        "address": address,
        "street": street,
        "urbanization": parts.get("urb"),
        "city": parts.get("city"),
        "state": parts.get("state"),
        "zip": parts.get("zip"),
        "latitude": round(float(str(point["y"])), 6),
        "longitude": round(float(str(point["x"])), 6),
        "match": "near" if differences else "as typed",
        "differences": [*differences],
        "areas": areas if with_areas else None,
        "not_inside": [*_not_inside(areas)] if with_areas else None,
        "street_parts": {label: parts[key] for key, label in _PARTS.items() if parts.get(key)},
    }
    if line.get("tigerLineId"):
        row["block"] = {
            "street_line_id": line["tigerLineId"],
            "side": {"L": "left", "R": "right"}.get(str(line.get("side"))),
            "first_number": parts.get("fromAddress"),
            "last_number": parts.get("toAddress"),
        }
    else:
        row["street_corner"] = True
    return {key: value for key, value in row.items() if value not in (None, "")}


def _tie(rows: Sequence[Facts]) -> str:
    """What tells the matches apart."""
    words = [frozenset(_words(str(row["street"]))) for row in rows]
    odd = {word for street in words for word in street if any(word not in one for one in words)}
    apart = {
        "a direction such as N": odd & _DIRECTIONS,
        "the full street name": odd - _DIRECTIONS,
        "the urbanization": len({row.get("urbanization") for row in rows}) > 1,
        "the city": len({row.get("city") for row in rows}) > 1,
        "the state": len({row.get("state") for row in rows}) > 1,
        "the ZIP Code": len({row.get("zip") for row in rows}) > 1,
    }
    helps = [label for label, differs in apart.items() if differs] or ["more of the address"]
    places = [*dict.fromkeys(str(row["address"]).replace(",", "") for row in rows)]
    more = f" and {len(places) - _LISTED} more" if len(places) > _LISTED else ""
    return (
        f"{len(rows)} places fit, so none is chosen: {', '.join(places[:_LISTED])}{more}. "
        f"To pick one, add {' or '.join(helps)}. The closest to your words comes "
        "first. shared_areas lists what they have in common. "
    )


def _shared(rows: Sequence[Facts]) -> Facts:
    """Areas that hold every match, so a tie can still answer which county it is."""
    every = [as_object(row["areas"]) for row in rows]
    return {
        key: _name(every[0], key)
        for key in _ORDER
        if key != "school_districts"
        and _code(every[0], key)
        and len({_code(areas, key) for areas in every}) == 1
    }


class _Answer:
    def __init__(self, text: str, typed: _Typed, rows: list[Facts], url: str) -> None:
        self.text, self.typed, self.rows, self.url = text, typed, rows, url

    @property
    def is_cut(self) -> bool:
        return len(self.rows) >= _MOST_MATCHES

    @property
    def result(self) -> str:
        if len(self.rows) > 1:
            return "several matches"
        return "one match" if self.rows else "no match"

    def facts(self) -> Facts:
        facts: Facts = {
            "typed": self.text,
            "result": self.result,
            "count": len(self.rows),
            "matches": [*self.rows],
        }
        if self.typed.unit:
            facts["unit"] = self.typed.unit
        if self.is_cut:
            facts["more_matches"] = True
        elif len(self.rows) > 1:
            facts["shared_areas"] = _shared(self.rows)
        return facts

    def explained(self) -> str:
        if not self.rows:
            return f"{self.typed.no_match()} "
        note = ""
        if self.is_cut:
            note = (
                f"The Census Geocoder returns at most {_MOST_MATCHES} matches, in alphabetical "
                "order, so more places fit and none is chosen. Add the city or ZIP Code. "
            )
            if "areas" not in self.rows[0]:
                note += "Areas are left out until one place is clear. "
        elif len(self.rows) > 1:
            note = _tie(self.rows)
        elif self.rows[0]["differences"]:
            note = "This is a near match. Read differences before you use it. "
        if any(self.typed.is_end_of_range(str(row["street"]).split()[0]) for row in self.rows):
            note += "You typed a range of numbers, and the map placed one end of it. "
        if any("street_corner" in row for row in self.rows):
            note += "The match is a street corner, not a building. "
        if _APARTMENT.search(self.typed.unit or ""):
            note += "An apartment may be a person's home. "
        return note


def _comparison(one: _Answer, other: _Answer) -> Facts:
    """Whether two answers are the same place, and why."""
    for label, answer in (("first", one), ("second", other)):
        if len(answer.rows) != 1:
            found = "matches several places" if answer.rows else "has no match"
            return {"verdict": "cannot tell", "reason": f"The {label} address {found}."}
    first, second = one.rows[0], other.rows[0]
    miles = _miles(first, second)
    same = first["street"] == second["street"] and miles <= _SAME_PLACE_MILES
    verdict = "same address" if same else "different addresses"
    reason = f"The map has {first['address']} and {second['address']}."
    if first["match"] == "near" or second["match"] == "near":
        verdict = f"probably {verdict}"
        reason += " At least one is a near match, so read differences."
    units, others = _unit_codes(one.typed.units), _unit_codes(other.typed.units)
    if same and units != others:
        reason += (
            " One address names a suite or floor that the other leaves out."
            if units < others or others < units
            else " The street address is the same and the suites differ."
        )
    if not same and miles <= _SAME_PLACE_MILES:
        reason += " They are close. A corner building can have an address on each street."
    return {"verdict": verdict, "reason": reason, "miles_apart": round(miles, 3)}


class UsAddressesAdapter(SourceAdapter):
    provider_id = "census-geocoder"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"addresses.match", "coordinates.lookup"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Census Geocoder",
            description=(
                "Geocode one US business address: clean it up, get its map point and find the "
                "county, city, metro area, census tract, congressional district and school "
                "district that contain it. Send business addresses only."
            ),
            homepage=_HOME,
            license=(
                "U.S. Government work. The Census Bureau states that you are free to reproduce "
                "census materials and asks to be cited as the source. No warranty."
            ),
            attribution="Source: U.S. Census Bureau, Census Geocoder",
            capabilities=(
                CapabilityDescriptor(
                    id="addresses.match",
                    summary=(
                        "Which county, metro area, congressional district and school district is "
                        "this business address in, how is it spelled correctly, and are these two "
                        "addresses the same place?"
                    ),
                    input_model=AddressMatch,
                ),
                CapabilityDescriptor(
                    id="coordinates.lookup",
                    summary=(
                        "Which US county, metro area, census tract, congressional district and "
                        "school district is this map point in?"
                    ),
                    input_model=CoordinatesLookup,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if capability_id == "addresses.match" and isinstance(options, AddressMatch):
                return await self._match(options)
            if capability_id == "coordinates.lookup" and isinstance(options, CoordinatesLookup):
                return await self._lookup(options)
        except KeyError as exc:
            raise UpstreamError(f"The Census Geocoder answer has no {exc}") from exc
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    async def _read(
        self, kind: str, params: dict[str, str], service: str = "geographies"
    ) -> tuple[Facts, str]:
        result = await self._http.get(
            f"{_HOME}{service}/{kind}",
            params={**params, **_MAP, "format": "json"},
            allowed_hosts=(HOST,),
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        try:
            ensure_success(result, provider=self.provider_id)
        except UpstreamRejected as exc:
            reason = " ".join(result.text.split())[:300]
            raise UpstreamRejected(
                f"{exc.message}: {reason}", upstream_status=exc.upstream_status
            ) from exc
        if "<title>Request Rejected" in result.text[:500]:
            raise UpstreamRejected(
                "The Census Geocoder refused this text. Send only the address, without code signs "
                "such as < and >."
            )
        return as_object(as_object(result.json()).get("result")), result.url

    async def _answer(
        self, text: str, kind: str, params: dict[str, str], urbanization: str | None = None
    ) -> _Answer:
        typed = _Typed(_spelled(text), urbanization)
        matches: list[Any] = []
        url = ""
        if typed.names_no_town:
            # Areas of 50 places take the publisher nine seconds, so ask for the places first.
            reply, url = await self._read(kind, params, "locations")
            matches = as_list(reply.get("addressMatches"))
        with_areas = len(matches) < _MOST_MATCHES
        if with_areas:
            reply, url = await self._read(kind, params)
            matches = as_list(reply.get("addressMatches"))
        rows = [_row(as_object(item), typed, with_areas=with_areas) for item in matches]
        # Closest to the typed words first.
        rows.sort(key=lambda row: len(as_list(row["differences"])))
        return _Answer(text, typed, rows, url)

    async def _match(self, options: AddressMatch) -> AdapterResult:
        if options.address:
            text, kind = options.address, "onelineaddress"
            params = {"address": _spelled(text)}
        else:
            state = "PR" if options.urbanization else options.state
            tail = " ".join(filter(None, (state, options.zip)))
            fields = (options.street, options.urbanization, options.city, tail)
            text = ", ".join(part for part in fields if part)
            named = {"street": options.street, "state": state, "zip": options.zip}
            if options.urbanization:
                kind = "addressPR"
                named |= {"urb": options.urbanization, "municipio": options.city}
            else:
                kind = "address"
                named |= {"city": _spelled(f"{options.city or ''}, {state}").split(",")[0]}
            params = {key: value for key, value in named.items() if value}
        asked = [self._answer(text, kind, params, options.urbanization)]
        if options.compare_with:
            line = options.compare_with
            asked.append(self._answer(line, "onelineaddress", {"address": _spelled(line)}))
        answers = await asyncio.gather(*asked)
        first = answers[0]
        rows = [row for answer in answers for row in answer.rows]
        data = first.facts()
        note = first.explained()
        if options.compare_with:
            data["comparison"] = _comparison(first, answers[1])
            data["compared_address"] = answers[1].facts()
            second = answers[1].explained()
            note += f"About the second address: {second}" if second else ""
        places = [as_object(row.get("areas") or {}) for row in rows]
        data["map"] = f"{_MAP['benchmark']}, {_MAP['vintage']}"
        if rows:
            note += _district_note(places) + _connecticut_note(places) + _MATCH_NOTE + _AREA_NOTE
        data["note"] = f"{note} {_PRIVACY}".replace("  ", " ").strip()
        return AdapterResult(
            data=data,
            primitives=[self._place(str(row["address"]), row) for row in rows],
            source_urls=[answer.url for answer in answers],
            page=Page(total=None if first.is_cut else len(first.rows)),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    async def _lookup(self, options: CoordinatesLookup) -> AdapterResult:
        point = {"x": f"{options.longitude:.7f}", "y": f"{options.latitude:.7f}"}
        reply, url = await self._read("coordinates", point)
        areas = _areas(as_object(reply.get("geographies") or {}))
        row: Facts = {
            "latitude": options.latitude,
            "longitude": options.longitude,
            "areas": areas,
            "not_inside": _not_inside(areas) if areas else [],
        }
        if areas:
            note = _district_note([areas]) + _connecticut_note([areas]) + _AREA_NOTE + " "
        else:
            note = (
                "No area holds this point. The map covers the states, DC, Puerto Rico and the "
                "island territories, and not other countries or the open sea. "
            )
            if options.latitude < 0 < options.longitude:
                note += "Latitude and longitude look swapped. "
            elif options.latitude > 0 and options.longitude > 0:
                note += "Longitude is negative in the states, so check for a missing minus sign. "
        names = [_name(areas, key) for key in ("city", "county", "state")]
        title = ", ".join(name for name in names if name)
        return AdapterResult(
            data={
                **row,
                "count": int(bool(areas)),
                "map": f"{_MAP['benchmark']}, {_MAP['vintage']}",
                "note": f"{note}Send the location of a business, never of a person's home.",
            },
            primitives=[self._place(title, row)] if areas else [],
            source_urls=[url],
            page=Page(total=int(bool(areas))),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    def _place(self, title: str, row: Facts) -> Primitive:
        areas = as_object(row.get("areas") or {})
        schools = [
            as_object(school)["name"] for school in as_list(areas.get("school_districts", []))
        ]
        names: Facts = {
            key: _name(areas, key) for key in _ORDER if key != "school_districts" and key in areas
        }
        keys = ("county", "city", "metro_area", "congressional_district")
        told = [name for key in keys if (name := _name(areas, key))]
        address = row.get("address")
        return Place(
            id=f"{self.provider_id}:{row['latitude']},{row['longitude']}:{address or 'point'}",
            provider=self.provider_id,
            title=title,
            name=title,
            summary="In " + ", ".join(told) if told else None,
            url=_HOME,
            address=str(address) if address else None,
            latitude=float(str(row["latitude"])),
            longitude=float(str(row["longitude"])),
            place_type="address" if address else "point",
            identifiers={
                f"{key}_code": code
                for key in ("county", "census_tract", "census_block_group", "metro_area")
                if (code := _code(areas, key))
            },
            labels=[str(row["match"])] if address else [],
            attributes={**names, "school_districts": schools},
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UsAddressesAdapter(http)]
