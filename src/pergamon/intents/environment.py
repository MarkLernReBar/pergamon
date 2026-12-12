"""Route English questions about natural events, space and coastal stations.

`EnvironmentRoute.station_search` declares a two-stage station lookup. Run the
single Photon ``places.search`` call for ``place_query``, take latitude and
longitude from its first place record, then call NOAA CO-OPS ``stations.list``
with the metadata's ``station_type``, ``radius_km`` and ``limit``. Coordinates
are never guessed: if that place record has no latitude or longitude, stop.
The result is a station match, not a tide prediction or a water-level reading.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.intents import Route, call
from pergamon.intents.locations import _admin_only, _norm, _pair, _us_state


class CoopsStationFollowUp(BaseModel, extra="forbid"):
    """Second stage of a place-name tide-station lookup, for the caller to run."""

    provider: Literal["noaa-coops"] = "noaa-coops"
    capability: Literal["stations.list"] = "stations.list"
    station_type: Literal["waterlevels"] = "waterlevels"
    latitude_from: Literal["place.latitude"] = "place.latitude"
    longitude_from: Literal["place.longitude"] = "place.longitude"
    radius_km: int = Field(ge=1, le=2000)
    limit: int = Field(ge=1, le=200)
    require_coordinates: bool = True


class EnvironmentRoute(Route):
    """Route plus the declared next stage for a place-based station search."""

    place_query: str | None = Field(default=None, min_length=1, max_length=200)
    station_search: CoopsStationFollowUp | None = None

    @model_validator(mode="after")
    def _one_follow_up(self) -> EnvironmentRoute:
        if self.station_search is None:
            return self
        if self.kind != "related" or not self.place_query:
            raise ValueError("station_search requires kind='related' and place_query")
        if self.calls != [call("photon", "places.search", query=self.place_query, limit=1)]:
            raise ValueError("station_search requires one exact Photon place lookup")
        return self


_WEAPON = re.compile(
    r"\b(?:missiles?|icbm|ballistic|warheads?|weapons?|military|air\s+defen[cs]e)\b",
    re.I,
)
_SPACE = re.compile(r"\b(?:launch|rocket|satellite|iss|space|spacecraft)\b", re.I)
_PERSON = re.compile(
    r"\b(?:track(?:ing)?|locate|where\s+is|position\s+of)\b.{0,40}"
    r"\b(?:person|individual|astronaut|someone|celebrity)\b",
    re.I | re.S,
)
_QUAKE = re.compile(r"\b(?:earthquakes?|quakes?|seismic|tremors?|aftershocks?)\b", re.I)
_QUAKE_SKIP = re.compile(
    r"\b(?:insurance|premium|retrofit|building\s+code|construction|cost|damage\s+estimate|"
    r"richter\s+scale|magnitude\s+scale|warning|tsunami|history\s+of|statistics)\b",
    re.I,
)
_ALERT = re.compile(r"\b(?:warnings?|alerts?|advisories|watches?)\b", re.I)
_EONET_TERMS: tuple[tuple[str, str], ...] = (
    (r"wildfires?|forest\s+fires?|bushfires?", "wildfires"),
    (r"volcan(?:oes?|ic)|eruptions?", "volcanoes"),
    (r"floods?|flooding", "floods"),
    (r"hurricanes?|cyclones?|typhoons?|severe\s+storms?", "severeStorms"),
    (r"droughts?", "drought"),
    (r"sea\s+ice|icebergs?", "seaLakeIce"),
    (r"heat\s+waves?|temperature\s+extremes?", "tempExtremes"),
    (r"landslides?|mudslides?", "landslides"),
)
_EONET = re.compile(
    r"\b(?:natural\s+(?:events?|disasters?)|" + "|".join(term for term, _ in _EONET_TERMS) + r")\b",
    re.I,
)
_EONET_SKIP = re.compile(r"\b(?:forecast|outlook|prediction|earthquakes?|tsunamis?)\b", re.I)
_TIDE = re.compile(r"\b(?:tides?|tidal|tide\s+gauges?|water\s+levels?|sea\s+level|co-?ops)\b", re.I)
_TIDE_SKIP = re.compile(r"\b(?:red\s+tide|tide\s+pods?|tide\s+detergent)\b", re.I)
_TIDE_PREDICTION = re.compile(
    r"\b(?:tide\s+tables?|tide\s+predictions?|high\s+tide\s+times?)\b", re.I
)
_TIDE_GENERIC = re.compile(
    r"(?i)^(?:the\s+)?(?:coast|coastline|ocean|sea|gulf|bay|beach|shore|harbou?r|pier|"
    r"dock|waterfront|us|usa|united\s+states|country|world)$"
)
_ISS = re.compile(r"\b(?:international\s+space\s+station|iss)\b", re.I)
_ISS_POSITION = re.compile(
    r"\b(?:where|position|coordinates?|latitude|longitude|location|located|right\s+now|"
    r"currently|now|track)\b",
    re.I,
)
_LAUNCH = re.compile(
    r"\b(?:rocket\s+launch(?:es)?|(?:rocket|space)\s+launch(?:es)?|"
    r"launch(?:es)?\s+(?:schedule|window|manifest)|upcoming\s+launch(?:es)?|"
    r"next\s+launch|spacex|falcon\s*9|starship|ariane|soyuz|artemis|spaceflight|"
    r"liftoff|blast\s?off)\b",
    re.I,
)
_LAUNCH_PAST = re.compile(
    r"\b(?:last|previous|past|earlier|history|historical|launched|was)\b", re.I
)
_LAUNCH_SCOPE = re.compile(
    r"\b(?:spacex|nasa|esa|isro|roscosmos|cnsa|blue\s+origin|rocket\s+lab|ula|"
    r"arianespace|cape\s+canaveral|vandenberg|kennedy\s+space\s+center|baikonur|"
    r"kourou|starbase|launch\s+site|launch\s+pad)\b",
    re.I,
)
_NWS = re.compile(
    r"\b(?:weather|nws|severe|tornado|thunderstorm|flood|hurricane|tropical\s+storm|"
    r"winter|blizzard|ice\s+storm|heat|wind|fire\s+weather|storm\s+surge)\b",
    re.I,
)
_EVENTS: tuple[tuple[str, str], ...] = (
    ("flash flood", "Flash Flood Warning"),
    ("severe thunderstorm", "Severe Thunderstorm Warning"),
    ("tropical storm", "Tropical Storm Warning"),
    ("winter storm", "Winter Storm Warning"),
    ("excessive heat", "Excessive Heat Warning"),
    ("hurricane", "Hurricane Warning"),
    ("tornado", "Tornado Warning"),
    ("flood", "Flood Warning"),
)
_WINDOW = re.compile(
    r"\b(?:past|last|previous)\s+(\d{1,3})?\s*"
    r"(minutes?|hours?|days?|weeks?|months?|years?)\b",
    re.I,
)
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
_MAG_RANGE = re.compile(
    r"\b(?:magnitude|mag\.?)\s*(?:between\s+)?(\d{1,2}(?:\.\d)?)\s*(?:-|–|to|and)\s*"
    r"(\d{1,2}(?:\.\d)?)",
    re.I,
)
_MAG = re.compile(
    r"(?:\bmagnitude\b|\bmag\.?\b|\bM(?=\d))\s*(?:of\s+)?"
    r"(?:(?:at\s+least|over|above|greater\s+than|>)\s*)?(\d{1,2}(?:\.\d)?)",
    re.I,
)
_MAG_MIN = re.compile(r"\b(?:at\s+least|over|above|greater\s+than|>)\s*(\d{1,2}(?:\.\d)?)\b", re.I)
_MAG_SORT = re.compile(r"\b(?:strongest|largest|biggest|most\s+powerful)\b", re.I)
_COUNT = re.compile(
    r"\b(?:top|latest|recent|first|next|show(?:\s+me)?|list|give(?:\s+me)?|return|find)\s+"
    r"(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.I,
)
_COUNT_NOUN = re.compile(
    r"\b(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(?:[a-z-]+\s+){0,2}(?:earthquakes?|quakes?|events?|launches?|stations?|alerts?)\b",
    re.I,
)
_NUMBERS = "one two three four five six seven eight nine ten".split()
_RADIUS = re.compile(
    r"\b(?:within|radius(?:\s+of)?)\s+(\d{1,4})\s*"
    r"(mi|miles?|km|kilometers?|kilometres?)\b",
    re.I,
)
_PLACE_NAME = re.compile(
    r"\b(?:in|near|around|at|off|across|through)\s+"
    r"((?:the\s+)?[A-Z][\w.'\-]*(?:\s+(?:of\s+)?[A-Z][\w.'\-]*){0,3})"
)


def _no(message: str, scope: str) -> Route:
    return Route(unsupported=message, scope=scope)


def _ask(message: str, scope: str, kind: Literal["lookup", "weather"] = "lookup") -> Route:
    return Route(clarify=message, scope=scope, kind=kind)


def _limit(text: str, maximum: int, default: int) -> int:
    match = _COUNT.search(text) or _COUNT_NOUN.search(text)
    if not match:
        return default
    raw = match.group(1).casefold()
    value = _NUMBERS.index(raw) + 1 if raw in _NUMBERS else int(raw)
    return value if 1 <= value <= maximum else default


def _radius(text: str) -> int:
    match = _RADIUS.search(text)
    if not match:
        return 150
    value = int(match.group(1))
    if match.group(2).casefold().startswith("mi"):
        value = round(value * 1.609344)
    return max(1, min(value, 2000))


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _day_end(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=UTC)


def _reversed_dates(text: str) -> bool:
    found = _ISO_DATE.findall(text)
    return len(found) >= 2 and found[1] < found[0]


def _bounds(text: str, now: datetime) -> tuple[datetime, datetime | None] | None:
    found = _ISO_DATE.findall(text)
    if found:
        days = [date(int(year), int(month), int(day)) for year, month, day in found[:2]]
        if len(days) == 2:
            if days[1] < days[0]:
                return None
            return _midnight(days[0]), _day_end(days[1])
        return _midnight(days[0]), _day_end(days[0])
    match = _WINDOW.search(text)
    if match:
        count = int(match.group(1) or 1)
        unit = match.group(2).casefold().removesuffix("s")
        if unit == "month":
            return now - timedelta(days=count * 30), None
        if unit == "year":
            return now - timedelta(days=count * 365), None
        return now - timedelta(**{unit + "s": count}), None
    if re.search(r"\btoday\b", text, re.I):
        return _midnight(now.date()), None
    if re.search(r"\byesterday\b", text, re.I):
        return _midnight(now.date() - timedelta(days=1)), _midnight(now.date())
    if re.search(r"\bthis\s+week\b", text, re.I):
        return now - timedelta(days=7), None
    if re.search(r"\bthis\s+month\b", text, re.I):
        return now - timedelta(days=30), None
    year = _YEAR.search(text)
    if year:
        value = int(year.group(1))
        return datetime(value, 1, 1, tzinfo=UTC), _day_end(date(value, 12, 31))
    return None


def _place_name(text: str) -> str | None:
    match = _PLACE_NAME.search(text)
    if not match:
        return None
    value = match.group(1).strip(" ,.")
    if re.search(
        r"\b(?:world|worldwide|global|past|last|recent|today|yesterday|magnitude|richter|scale)\b",
        value,
        re.I,
    ):
        return None
    return value or None


def _event(text: str) -> str | None:
    if "warning" not in text.casefold():
        return None
    for phrase, name in _EVENTS:
        if re.search(r"\b" + re.escape(phrase) + r"\b", text, re.I):
            return name
    return None


def _earthquakes(text: str) -> Route | None:
    if not _QUAKE.search(text) or _QUAKE_SKIP.search(text):
        return None
    now = datetime.now(UTC)
    if _reversed_dates(text):
        return _ask("The end date is before the start date.", "USGS earthquake window")
    bounds = _bounds(text, now)
    if bounds and bounds[0] > now:
        return _ask("The requested time window starts in the future.", "USGS earthquake window")
    if _MAG_RANGE.search(text):
        return _no(
            "USGS earthquake search filters by minimum magnitude only; an upper magnitude "
            "bound would be ignored.",
            "USGS earthquake magnitude range",
        )
    if _MAG_SORT.search(text):
        return _no(
            "USGS returns earthquakes newest first; sorting by magnitude is not available here.",
            "USGS earthquake magnitude ordering",
        )
    magnitude: float | None = None
    match = _MAG.search(text)
    if match:
        magnitude = float(match.group(1))
    else:
        match = _MAG_MIN.search(text)
        tail = text[match.end() : match.end() + 12] if match else ""
        if match and not re.search(r"\b(?:hours?|days?|weeks?|months?|years?)\b", tail, re.I):
            magnitude = float(match.group(1)) if float(match.group(1)) <= 10 else None
        elif re.search(r"\bmagnitude\b", text, re.I):
            return _ask("What minimum earthquake magnitude?", "USGS earthquake magnitude")
    if magnitude is not None and not 0 <= magnitude <= 10:
        return _ask("Use a magnitude between 0 and 10.", "USGS earthquake magnitude bounds")
    if _place_name(text) or _us_state(text):
        return _no(
            "USGS earthquake search here filters by time and minimum magnitude only; "
            "geographic filtering is not available.",
            "USGS earthquake place filter",
        )
    limit = _limit(text, 100, 20)
    options: dict[str, JsonValue] = {"limit": limit}
    if magnitude is not None:
        options["min_magnitude"] = magnitude
    if bounds:
        options["start_time"] = _stamp(bounds[0])
        if bounds[1] is not None:
            options["end_time"] = _stamp(bounds[1])
    details = []
    if magnitude is not None:
        details.append(f"magnitude {magnitude:g} and above")
    if bounds:
        details.append(
            f"since {bounds[0]:%Y-%m-%d %H:%M} UTC"
            if bounds[1] is None
            else f"{bounds[0]:%Y-%m-%d %H:%M} to {bounds[1]:%Y-%m-%d %H:%M} UTC"
        )
    scope = "USGS earthquakes" + (f", {', '.join(details)}" if details else " (latest)")
    return Route(calls=[call("usgs", "earthquakes.search", **options)], kind="lookup", scope=scope)


def _eonet(text: str) -> Route | None:
    if not _EONET.search(text) or _EONET_SKIP.search(text) or _ALERT.search(text):
        return None
    if re.search(r"\bearths?quakes?\b", text, re.I):
        return None
    now = datetime.now(UTC)
    if _reversed_dates(text):
        return _ask("The end date is before the start date.", "NASA EONET window")
    bounds = _bounds(text, now)
    if bounds and bounds[0] > now:
        return _ask("The requested time window starts in the future.", "NASA EONET window")
    if _place_name(text) or _us_state(text):
        return _no(
            "NASA EONET filters by bounding box, not place name; current global events are "
            "available without a place filter.",
            "NASA EONET place filter",
        )
    categories: list[str] = []
    low = text.casefold()
    for term, category in _EONET_TERMS:
        if re.search(r"\b(?:" + term + r")\b", low) and category not in categories:
            categories.append(category)
    if len(categories) > 3:
        return _ask(
            "Which up to three natural-event categories should I check?", "EONET categories"
        )
    options: dict[str, JsonValue] = {"status": "open", "limit": _limit(text, 100, 10)}
    if bounds:
        days = max(1, math.ceil(((bounds[1] or now) - bounds[0]).total_seconds() / 86400))
        if days > 365:
            return _no(
                "NASA EONET only returns events from the past 365 days.", "NASA EONET time range"
            )
        options["days"], options["status"] = days, "all"
    elif re.search(r"\brecent\b", text, re.I):
        options["days"], options["status"] = 30, "all"
    calls = [call("eonet", "events.list", **options, category=category) for category in categories]
    if not calls:
        calls = [call("eonet", "events.list", **options)]
    scope = f"NASA EONET {', '.join(categories) if categories else 'all categories'}"
    scope += f", past {options['days']} days" if "days" in options else ", currently open"
    return Route(calls=calls, kind="lookup", scope=scope)


def _coops_place(text: str) -> str | None:
    match = re.search(r"\b(?:near|around|in|at|off|by|for)\s+(.+)$", text, re.I)
    if match:
        value = re.sub(
            r"(?i)\b(?:today|tonight|now|right\s+now|currently|please)\b", " ", match.group(1)
        )
        value = re.sub(r"(?i)^\s*the\s+", "", value)
        value = _norm(value).strip(" ,;:-?")
        if value and not re.search(r"\b(?:past|last|week|month|year)\b", value, re.I):
            return value
    cleaned = re.sub(
        r"(?i)\b(?:noaa|co-?ops|tides?|tidal|water|levels?|sea|current|currently|right\s+now|"
        r"now|stations?|gauges?|near|around|at|in|for|off|by|of|the|please|show|list|find|"
        r"give|me|any)\b",
        " ",
        text,
    )
    return _norm(cleaned).strip(" ,;:-?") or None


def _tides(text: str) -> Route | None:
    if not _TIDE.search(text) or _TIDE_SKIP.search(text):
        return None
    if _TIDE_PREDICTION.search(text):
        return _no(
            "Tide predictions are not available; this route finds NOAA CO-OPS water-level "
            "stations by place or coordinates.",
            "NOAA CO-OPS tide predictions",
        )
    radius, limit = _radius(text), _limit(text, 200, 10)
    pair = _pair(text)
    named = re.search(r"\b(?:named|called)\s+([A-Za-z0-9][\w .'\-]{1,58})$", text, re.I)
    if not pair and not named:
        place = _coops_place(text)
        if not place or re.fullmatch(r"(?i)(?:me|here|my\s+(?:location|area))", place):
            return _ask(
                "Which coastal city or coordinates should I use for tide stations?",
                "NOAA CO-OPS station lookup needs a place or coordinates",
            )
        if re.fullmatch(r"\d{4,9}", place):
            return _no(
                "Tide-station lookup needs a place name or coordinates, not a ZIP code or "
                "station id.",
                "NOAA CO-OPS numeric identifier",
            )
        if _admin_only(place) or _TIDE_GENERIC.fullmatch(place):
            return _ask(
                f"Which coastal city or coordinates in {place}?"
                if _admin_only(place)
                else "Which coastal city or coordinates should I use?",
                "NOAA CO-OPS station lookup needs a coastal city or coordinates",
            )
        if len(place) > 200:
            return _ask("Which shorter place name should I use?", "NOAA CO-OPS place name")
        return EnvironmentRoute(
            calls=[call("photon", "places.search", query=place, limit=1)],
            kind="related",
            place_query=place,
            station_search=CoopsStationFollowUp(radius_km=radius, limit=limit),
            subject=place,
            scope=f"Place lookup for {place}, then NOAA CO-OPS water-level stations within "
            f"{radius} km of its coordinates",
        )
    if pair:
        options: dict[str, JsonValue] = {
            "latitude": pair[0],
            "longitude": pair[1],
            "radius_km": radius,
            "station_type": "waterlevels",
            "limit": limit,
        }
        scope = f"NOAA CO-OPS water-level stations within {radius} km of {pair[0]:g}, {pair[1]:g}"
    else:
        name = _norm(named.group(1)).strip(" ,.") if named else ""
        options = {"name_contains": name, "station_type": "waterlevels", "limit": limit}
        scope = f"NOAA CO-OPS stations with a name containing {name!r} (name match, not nearest)"
    return Route(calls=[call("noaa-coops", "stations.list", **options)], kind="lookup", scope=scope)


def _iss(text: str) -> Route | None:
    if not _ISS.search(text):
        return None
    if re.search(r"\b(?:crew|astronauts?|people|personnel|occupants?)\b", text, re.I):
        return _no("ISS crew status is not available from this route.", "ISS position only")
    if re.search(r"\b(?:was|were|yesterday|history|historical)\b", text, re.I):
        return _no(
            "Only the current ISS position is available, not past positions.",
            "ISS current position only",
        )
    if re.search(
        r"\b(?:pass|passes|visible|visibility|orbit\s+path|trajectory|ground\s+track)\b", text, re.I
    ):
        return _no(
            "ISS visibility passes and orbit paths are not available.", "ISS current position only"
        )
    if not _ISS_POSITION.search(text):
        return None
    return Route(
        calls=[call("wheretheiss", "satellites.get", id=25544)],
        kind="lookup",
        subject="International Space Station",
        scope="Current ISS position (NORAD 25544)",
    )


def _launches(text: str) -> Route | None:
    if not _LAUNCH.search(text):
        return None
    if _LAUNCH_PAST.search(text):
        return _no(
            "Only scheduled upcoming launches are available; past launches are not part of "
            "this route.",
            "Upcoming rocket launches only",
        )
    if _LAUNCH_SCOPE.search(text):
        return _no(
            "The upcoming-launch feed is global and cannot filter by agency, launch site, "
            "or mission.",
            "Upcoming rocket launches (global)",
        )
    count = _limit(text, 100, 10)
    if re.search(r"\bnext\b", text, re.I) and not (_COUNT.search(text) or _COUNT_NOUN.search(text)):
        count = 1
    return Route(
        calls=[call("launchlibrary", "launches.upcoming", limit=count)],
        kind="lookup",
        scope=f"Next {count} scheduled rocket launch(es) worldwide",
    )


def _alerts(text: str) -> Route | None:
    if not _ALERT.search(text) or not _NWS.search(text):
        return None
    state = _us_state(text)
    if state is None:
        return _ask(
            "Which US state should I check for active weather warnings?",
            "NWS active alerts by US state",
            kind="weather",
        )
    event = _event(text)
    options: dict[str, JsonValue] = {"area": state}
    if event:
        options["event"] = event
    label = f"{event} in {state}" if event else f"active weather alerts for {state}"
    return Route(
        calls=[call("nws", "alerts.active", **options)],
        kind="weather",
        scope=f"NWS {label}",
    )


def interpret(question: str) -> Route | None:
    """Route one raw English question, or return None when it is unrelated."""
    if not question or len(question) > 300:
        return None
    text = _norm(question).rstrip(" ?")
    if not text or "://" in text:
        return None
    if _WEAPON.search(text) and _SPACE.search(text):
        return _no("Weapons and military tracking are out of scope.", "Civil public-data sources")
    if _PERSON.search(text):
        return _no("Tracking individual people is out of scope.", "Public objects, not people")
    for handler in (_alerts, _earthquakes, _eonet, _tides, _iss, _launches):
        route = handler(text)
        if route is not None:
            return route
    return None
