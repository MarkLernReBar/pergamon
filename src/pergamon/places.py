"""Post-lookup selection: keep the records that answer what the question asked for.

Directories answer a free-text query with everything that mentions it. The question
still names one place, one station, one network or one described event, so the runner
filters and orders the returned records before they become cited rows, and reports
incompleteness instead of padding.

The module also holds the shared phrase extractor used by the location router. A long
customer-style question states the subject in framing text ("Mackinac Island in Lake
Huron is famous for banning cars. Which ZIP code ...") and then refers back to it, so
the router needs the same clause and phrase handling the selector uses.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from pergamon.intents import Route, call
from pergamon.questions import Link, Row
from pergamon.run import Pick, Run

# Geocoders answer with one best match; station and network directories list matches.
_GEOCODER = frozenset({"places.search", "places.reverse", "geocoding.search"})
_SETTLEMENT = frozenset(
    {
        "city",
        "town",
        "village",
        "hamlet",
        "suburb",
        "district",
        "locality",
        "municipality",
        "county",
        "state",
        "province",
        "region",
        "country",
    }
)
# A question about one named place wants the populated place, not a same-named suburb.
_POPULATED = frozenset({"city", "town", "village", "hamlet", "municipality", "borough"})

# The publisher's own spelling for a directory query may carry diacritics the question
# omits, so a miss is retried once with a shorter query and filtered again by name.
_SEARCHABLE = frozenset({"places.search", "networks.search", "locations.search"})
# Directories index one row per location, so a city filter needs the whole match page.
_DIRECTORY = frozenset({"networks.search", "locations.search"})
_STEM_WIDTH = 5

# A clause boundary where a new request starts, or where the question contrasts the
# subject with something else ("as opposed to its other stops").
_CLAUSE_SPLIT = re.compile(
    r"(?i)\?+|;|,\s*(?:and|but|while|plus)\b|"
    r"\s+(?:and|but)\s+(?=(?:what|which|where|when|how|who|list|give|show|is|are|do|does|i)\b)"
)
_CONTRAST = re.compile(
    r"(?i)\s*,?\s*(?:as\s+opposed\s+to|rather\s+than|instead\s+of|unlike|other\s+than|"
    r"not\s+(?:its|the|their|this|that|those|these))\b.*$"
)
# A short capitalised abbreviation ("St.", "Mt.", "Dr.") ends a word, not a sentence.
_SENTENCE = re.compile(r"(?<!\b[A-Z][a-z]\.)(?<=[.!?])\s+(?=[\"'“‘(]?[A-Z0-9])")
_LEADING_SKIP = frozenset(
    """
    i we you he she it they this that these those the a an one two three some any all both
    each every no not when while after before since as if in on at for by to from with
    during there here my our your their its his her
    """.split()
)


def fold(text: str) -> str:
    """Casefolded, accent-folded words, so a record and a question can meet."""
    value = re.sub(r"[\u0300-\u036f]", "", unicodedata.normalize("NFKD", text.casefold()))
    words = re.findall(r"\w+", value)
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def clauses(text: str) -> list[str]:
    """Split a question into the clauses a subject or a request can occupy."""
    found: list[str] = []
    for piece in _SENTENCE.split(text.strip()):
        for part in _CLAUSE_SPLIT.split(piece):
            part = _CONTRAST.sub("", part).strip(" ,;:-")
            if part:
                found.append(part)
    return found


def leading_phrase(clause: str) -> str | None:
    """The capitalised noun phrase a statement opens with, before its verb."""
    match = re.match(
        r"([A-Z][\w'’.-]*(?:\s+(?:of|the|de|del|di|da|van|von|der|la|le|el|al|and|&)?"
        r"\s*[A-Z0-9][\w'’.-]*)*)",
        clause.strip(),
    )
    if not match:
        return None
    phrase = match.group(1).strip(" ,;:-")
    # A contraction ("I'm", "we've", "that's") opens a statement the same way its stem does.
    head = re.split(r"['’]", phrase.split()[0].casefold())[0]
    if head in _LEADING_SKIP or len(phrase) < 3:
        return None
    return phrase


def focus_phrase(
    clause: str, cues: re.Pattern[str], edge: str = "", *, proper: bool = False
) -> str | None:
    """The phrase after a locating cue in a clause, trimmed of domain words.

    With ``proper``, the first cue whose phrase opens with a name is used, so framing
    text like "I have to post this to Sitka in Alaska" yields the place, not the verb.
    """
    for match in cues.finditer(clause):
        value = trim_edges(clause[match.end() :], edge)
        if not value:
            continue
        if proper and not value[:1].isupper():
            continue
        return value
    return None


def trim_edges(value: str, edge: str) -> str:
    """Remove domain words and articles from both ends of a phrase."""
    if not edge:
        return " ".join(value.split()).strip(" ,;:-")
    pattern = re.compile(r"(?i)\b(?:" + edge + r")\b")
    value = " ".join(value.split()).strip(" ,;:-")
    while value:
        head = pattern.match(value)
        tail = re.search(r"(?i)\s+(?:" + edge + r")$", value)
        if head:
            value = value[head.end() :].strip(" ,;:-")
        elif tail:
            value = value[: tail.start()].strip(" ,;:-")
        else:
            break
    return value.strip()


def _text(pick: Pick) -> str:
    record = pick.record
    values = [
        record.title,
        *(record.facts.get(key) for key in ("name", "city", "address", "state", "country")),
    ]
    return " " + " ".join(fold(value) for value in values if isinstance(value, str)) + " "


def _evidence(pick: Pick) -> str:
    """Every string the publisher attached, for matching a concern stated in the question."""
    parts = [pick.record.title]
    for value in pick.record.facts.values():
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str))
    return fold(" ".join(parts))


def _filer(pick: Pick) -> str:
    for key in ("manufacturer", "organizer", "filer", "company", "publisher", "issuer"):
        value = pick.record.facts.get(key)
        if isinstance(value, str):
            return fold(value)
        if isinstance(value, list):
            return fold(" ".join(str(item) for item in value))
    return ""


class PlaceRoute(Route):
    """A lookup plus the conditions the returned records must still satisfy.

    ``target`` is the name the records must carry; ``region``/``region_codes`` narrow it;
    ``demand`` are terms the question states as the concern; ``exclude`` names a filer the
    question rules out; ``fields`` are the publisher attributes the answer needs.
    """

    target: str | None = None
    # A name guessed from word order must be the record's own name, not a mention in it.
    exact_name: bool = False
    # The country a directory query is limited to, spelled out for a second gazetteer.
    country_name: str | None = None
    # A capital asked for by country: the country's name and ISO code, resolved through a
    # registry that states the relation and then located by a gazetteer.
    capital_of: str | None = None
    capital_code: str | None = None
    settlement: bool = False
    region: str | None = None
    region_codes: tuple[str, ...] = ()
    # Finer qualifiers the question states ("Cuzco Department"); a record that states them
    # is preferred, and one that cannot be checked against them is reported as such.
    qualifiers: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    demand: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


def _named(pick: Pick, target: str) -> bool:
    """Whether the record's own title (or, for a directory entry, its slug) is the target."""
    if fold(pick.record.title) == target:
        return True
    slug = pick.record.id.rsplit(":", 1)[-1]
    return pick.record.id.startswith("citybikes:") and fold(slug.replace("-", " ")) == target


def _matches(route: PlaceRoute, records: list[Pick]) -> tuple[list[Pick], list[Pick]]:
    """Split records into exact name matches and records that mention the target."""
    target = fold(route.target) if route.target else ""
    region = fold(route.region) if route.region else ""
    codes = {code.casefold() for code in route.region_codes}
    exact: list[Pick] = []
    loose: list[Pick] = []
    for pick in records:
        if route.settlement and not _populated(pick):
            continue
        text = _text(pick)
        if region:
            value = pick.record.facts.get("country_code") or pick.record.facts.get("countrycode")
            code = str(value).casefold() if value is not None else ""
            if f" {region} " not in text and (not code or code not in codes):
                continue
        if not target:
            loose.append(pick)
        elif _named(pick, target):
            exact.append(pick)
        elif f" {target} " in text and not route.exact_name:
            loose.append(pick)
    return exact, loose


def _prefer_stated(run: Run, route: PlaceRoute, picks: list[Pick]) -> list[Pick]:
    """Keep the records that state every finer qualifier the question gave, when any do."""
    wanted = [fold(item) for item in route.qualifiers if fold(item)]
    if not wanted or not picks:
        return picks
    stated = [p for p in picks if all(f" {item} " in _text(p) for item in wanted)]
    if stated:
        return stated
    run.note(
        "No returned record states "
        + " or ".join(repr(item) for item in route.qualifiers)
        + ". The match rests on the name and the country."
    )
    return picks


def _settled(pick: Pick) -> bool:
    kind = pick.record.facts.get("place_type")
    if not isinstance(kind, str):
        return False
    return kind.startswith("PPL") or kind.casefold() in _SETTLEMENT


def _populated(pick: Pick) -> bool:
    kind = pick.record.facts.get("place_type")
    if not isinstance(kind, str):
        return False
    # GeoNames: PPL is an ordinary populated place, PPLA* an administrative seat, PPLC the
    # national capital and PPLG a seat of government; PPLX (a section) and PPLH are not.
    if kind in {"PPL", "PPLC", "PPLG"} or kind.startswith("PPLA"):
        return True
    return kind.casefold() in _POPULATED


async def _translated_city(
    run: Run, route: PlaceRoute, records: list[Pick], size: int
) -> list[Row]:
    """Resolve a translated name only through a shared map object type and number."""
    primary = route.calls[0]
    if not route.settlement or primary.provider != "photon" or not run.remaining:
        return []
    local = {p.record.id: p for p in records if _populated(p)}
    if not local:
        return []
    english = await run.read(
        primary.model_copy(update={"options": {**primary.options, "language": "en"}}),
        size,
        columns=route.fields,
    )
    exact, _ = _matches(route, english)
    if len(exact) != 1 or not (original := local.get(exact[0].record.id)):
        return []
    page = exact[0]
    ids = original.record.identifiers
    if not all(
        ids.get(k) and ids[k] == page.record.identifiers.get(k) for k in ("osm_type", "osm_id")
    ):
        return []
    row = original.row()
    row.fields["english_title"] = page.fact("title")
    row.fields["english_identifiers"] = page.fact("identifiers")
    row.links["translation"] = Link(
        status="match",
        reason="The same map object type and number carry both names.",
        fields=["title", "identifiers", "english_title", "english_identifiers"],
    )
    return [row]


def _locale(pick: Pick) -> str:
    """The administrative surroundings a record states, as a comparable key."""
    values = [
        pick.record.facts.get(key)
        for key in ("state", "admin1", "district", "county", "city", "country", "address")
    ]
    return fold(" ".join(value for value in values if isinstance(value, str)))


def _preferred(route: PlaceRoute, picks: list[Pick]) -> list[Pick]:
    capabilities = {c.capability for c in route.calls}
    if capabilities & {"places.reverse"}:
        return picks[:1]
    if capabilities & _GEOCODER:
        settled = [pick for pick in picks if _settled(pick)]
        return (settled or picks)[:1]
    return picks


def _score(route: PlaceRoute, pick: Pick) -> int:
    """Terms in the record's own title weigh more than the same term in a summary."""
    title = fold(pick.record.title)
    text = _evidence(pick)
    total = 0
    for term in route.demand:
        if term and term in title:
            total += 2
        elif term and term in text:
            total += 1
    return total


def _narrow(run: Run, route: PlaceRoute, picks: list[Pick]) -> list[Pick]:
    """Drop records the question rules out and keep those naming the stated concern."""
    kept = picks
    if route.exclude:
        passed = [pick for pick in kept if not any(term in _filer(pick) for term in route.exclude)]
        if len(passed) != len(kept):
            run.note("Records were filtered by the filer the question rules out.")
        if not passed:
            run.note(
                "Every returned record names the excluded filer. "
                "The stated distinction may not exist for this vehicle.",
                incomplete=True,
            )
            return []
        kept = passed
    if route.demand:
        scores = [(pick, _score(route, pick)) for pick in kept]
        best = max((score for _, score in scores), default=0)
        if best:
            kept = [pick for pick, score in scores if score == best]
        else:
            run.note(
                "No returned record describes the concern stated in the question. "
                "The rows below are unfiltered."
            )
    return kept


async def _retry_spelling(run: Run, route: PlaceRoute, size: int) -> list[Pick]:
    """Ask a directory again with a shorter query when its own spelling differs."""
    if not route.target or len(route.calls) != 1:
        return []
    call = route.calls[0]
    if call.capability not in _SEARCHABLE or "query" not in call.options:
        return []
    word = fold(route.target).split(" ", 1)[0]
    if not word.isalpha() or len(word) <= _STEM_WIDTH:
        return []
    stem = word[:_STEM_WIDTH]
    if stem == fold(str(call.options.get("query", ""))):
        return []
    options = {**call.options, "query": stem}
    picks = await run.read(call.model_copy(update={"options": options}), size, columns=route.fields)
    if picks:
        run.note("The directory may spell this name differently. Retried with a shorter query.")
    return picks


_CITY_TYPES = frozenset({"city", "town", "village", "municipality"})
_AREA_TYPES = frozenset({"state", "district"})


def _osm_key(pick: Pick) -> tuple[str | None, str | None]:
    ids = pick.record.identifiers
    return ids.get("osm_type"), ids.get("osm_id")


async def _endonym_networks(
    run: Run, route: PlaceRoute, size: int
) -> tuple[list[Pick], Pick, str] | None:
    """Find networks a directory lists under the city's local name.

    Directories spell a city the way its country does ("Wien"), while a question often uses
    the exonym ("Vienna"). One map object that carries both names ties them together, the
    same test used for translated municipalities. The city's own point stays a separate
    reference because the map and the directory use different points.
    """
    primary = route.calls[0]
    if (
        primary.provider != "citybikes"
        or not route.target
        or route.exact_name
        or run.remaining < 3
    ):
        return None
    # The map lookup is previewed with the route; it identifies the city, never answers.
    search = next((c for c in route.alternatives if c.provider == "photon"), None)
    if search is None:
        return None
    columns = ("country", "country_code")
    local = await run.read(search, 5, columns=columns)
    english = await run.read(
        search.model_copy(update={"options": {**search.options, "language": "en"}}),
        5,
        columns=columns,
    )
    code = str(primary.options.get("country") or "").casefold()
    target = fold(route.target)

    def city(pick: Pick, kinds: frozenset[str]) -> bool:
        kind = pick.record.facts.get("place_type")
        country = str(pick.record.facts.get("country_code") or "").casefold()
        return (
            isinstance(kind, str)
            and kind.casefold() in kinds
            and fold(pick.record.title) == target
            and (not code or country == code)
        )

    # A city that is also an administrative area (a city-state, a federal district) is typed
    # as a state or district by the map, so those count when no settlement carries the name.
    named = [pick for pick in english if city(pick, _CITY_TYPES)] or [
        pick for pick in english if city(pick, _AREA_TYPES)
    ]
    keys = {_osm_key(p) for p in named}
    if not keys or any(None in key for key in keys):
        return None
    by_key = {_osm_key(p): p for p in local}
    # Several map objects may share the name, but only one local spelling can be searched.
    spellings = {by_key[key].record.title for key in keys if key in by_key}
    if len(spellings) != 1 or not all(key in by_key for key in keys) or (
        len(keys) > 1 and fold(next(iter(spellings))) == target
    ):
        if len(keys) > 1:
            run.note(
                "Several map places carry this name, so a local spelling was not assumed.",
                incomplete=True,
            )
        return None
    original = by_key[next(iter(keys))]
    spelled = original.record.title
    if not spelled or fold(spelled) == target:
        return None
    options = {**primary.options, "query": spelled[:60]}
    picks = await run.read(
        primary.model_copy(update={"options": options}), size, columns=route.fields
    )
    # A directory can shorten the generic Spanish prefix in a municipal name.
    # Accept the abbreviation only if the complete city and country both match.
    country = str(original.record.facts.get("country_code") or "").upper()
    if not picks and country and re.match(r"(?i)^ciudad\s+", spelled) and run.remaining:
        short = re.sub(r"(?i)^ciudad\s+", "Cd ", spelled)
        if len(short) <= 60:
            options = {**options, "query": short, "country": country}
            candidates = await run.read(
                primary.model_copy(update={"options": options}), size, columns=route.fields
            )
            picks = [
                pick for pick in candidates
                if fold(str(pick.record.facts.get("address"))) == fold(f"{short}, {country}")
            ]
            if picks:
                run.note(f"The directory abbreviates {spelled!r} as {short!r}.")
                return picks, original, short
    if picks:
        run.note(
            f"The directory lists this city as {spelled!r}. One map object carries both names."
        )
    return picks, original, spelled


async def _city_reference(run: Run, route: PlaceRoute, primary: Pick) -> Row:
    """Compare named municipal points independently of weather grid coordinates."""
    row = primary.row()
    if (
        not route.target
        or not route.region
        or not route.alternatives
        or route.calls[0].capability != "geocoding.search"
        or route.alternatives[0].provider != "photon"
        or not primary.record.id.startswith("openmeteo:")
        or fold(primary.record.title) != fold(route.target)
        or not _settled(primary)
        or not run.remaining
    ):
        return row
    alternate = route.alternatives[0]
    points = await run.read(
        alternate.model_copy(update={"options": {**alternate.options, "language": "en"}}), 5
    )
    exact, _ = _matches(route, points)
    cities = [p for p in exact if p.record.facts.get("place_type") in ("city", "town", "village")]
    if len(cities) != 1:
        run.note("A second gazetteer did not give a unique municipal point for this name.")
        return row
    other = cities[0].row()
    names = ("title", "address", "latitude", "longitude")
    if not all(k in row.fields and k in other.fields for k in names):
        return row
    row.fields.update({"map_" + k: v for k, v in other.fields.items()})
    row.links["map_point"] = Link(
        status="unresolved",
        reason="Same place name and region. The gazetteers use different reference points "
        "and share no registry identifier.",
        fields=[*names, *["map_" + name for name in names]],
    )
    run.note(
        "The map point is a separate reference for this place name. "
        "Neither point represents an exact building address."
    )
    return row


async def _capital_city(run: Run, route: PlaceRoute, size: int) -> list[Row]:
    """Locate the capital a registry states for a country, citing each step.

    The country is the Wikidata entity whose ISO code is the one the question's country
    carries. Its single current capital is located by a gazetteer place with the same name
    in the same country. Several capitals, an ended or contested statement, a different
    country or an ambiguous place leave the capital unconfirmed.
    """
    assert route.capital_of and route.capital_code
    owner = route.capital_of
    code = route.capital_code.casefold()
    candidates = await run.read(route.calls[0], 5)
    # A registry entity is large, so read the ones labelled with the name first and few.
    labelled = sorted(candidates, key=lambda p: fold(p.record.title) != fold(owner))
    country: Pick | None = None
    for candidate in labelled[:3]:
        key = candidate.record.identifiers.get("wikidata")
        if not key or run.remaining < 3:
            continue
        got = await run.read(call("wikidata", "entities.get", id=key, language="en"), 1)
        entity = next((p for p in got if p.record.identifiers.get("wikidata") == key), None)
        if entity and str(entity.record.identifiers.get("country_iso2", "")).casefold() == code:
            country = entity
            break
    if country is None:
        run.note(
            f"No registry entity for {owner!r} carries ISO code {code.upper()}.",
            incomplete=True,
        )
        return []
    capital_key = country.record.identifiers.get("capital_wikidata")
    if not capital_key:
        run.note(
            f"The registry does not state exactly one current capital for {country.record.title}. "
            "Several, ended or contested capitals leave it unconfirmed.",
            incomplete=True,
        )
        return []
    got = await run.read(call("wikidata", "entities.get", id=capital_key, language="en"), 1)
    capital = next((p for p in got if p.record.identifiers.get("wikidata") == capital_key), None)
    if capital is None or not capital.record.title or capital.record.title == capital_key:
        run.note("The registry's capital entity has no readable name.", incomplete=True)
        return []
    name = fold(capital.record.title)
    places: list[Pick] = []
    for query in (f"{capital.record.title}, {owner}", capital.record.title):
        found = await run.read(
            call("openmeteo", "geocoding.search", name=query, count=10),
            10,
            columns=("country_code", "country", "admin1"),
        )
        places = [
            p
            for p in found
            if fold(p.record.title) == name
            and str(p.record.facts.get("country_code", "")).casefold() == code
        ]
        if places or run.remaining < 1:
            break
    capitals = [p for p in places if str(p.record.facts.get("place_type")) == "PPLC"]
    chosen = capitals or places
    if len(chosen) != 1:
        run.note(
            f"{'Several' if chosen else 'No'} gazetteer places named {capital.record.title!r} "
            f"in {country.record.title} could be its capital.",
            incomplete=True,
        )
        return []
    place = chosen[0]
    row = place.row()
    row.fields["capital_of"] = country.fact("title")
    row.fields["country_iso2"] = country.fact("identifiers.country_iso2")
    row.fields["capital_label"] = capital.fact("title")
    row.fields["capital_wikidata"] = capital.fact("identifiers.wikidata")
    row.links["capital_chain"] = Link(
        status="match" if capitals else "unresolved",
        reason=(
            "The registry states this entity as the country's only current capital. The "
            "gazetteer place has the same name, the same country code"
            + (" and its capital feature class." if capitals else ", but no capital class.")
            + " The two sources share no identifier."
        ),
        fields=["country_iso2", "capital_label", "title"],
    )
    return [row]


async def collect(run: Run, route: Route) -> list[Row]:
    """Read the route's calls, then keep and order only the records the question asked for."""
    if not isinstance(route, PlaceRoute):
        raise TypeError("collect() needs a PlaceRoute")
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    if route.capital_of:
        return await _capital_city(run, route, size)
    if route.demand or route.exclude:
        size = max(size, 20)
    if route.target and route.limit is None and {c.capability for c in route.calls} & _DIRECTORY:
        size = max(size, 20)
    if len(route.calls) == 1:
        groups = [await run.read(route.calls[0], size, columns=route.fields)]
    else:
        groups = await run.read_many(route.calls, size, columns=route.fields)
    if not any(groups) and route.alternatives and route.calls[0].provider != "citybikes":
        for substitute in route.alternatives:
            alternate = await run.read(substitute, size, columns=route.fields)
            if alternate:
                run.note(
                    "The primary lookup had no usable records. "
                    f"Results came from {substitute.provider}."
                )
                groups = [alternate]
                break
    if any(groups) and not all(groups):
        run.note("Some requested sources returned no records.", incomplete=True)
    records: list[Pick] = []
    seen: set[str] = set()
    for group in groups:
        for pick in group:
            if pick.record.id not in seen:
                seen.add(pick.record.id)
                records.append(pick)
    exact, loose = _matches(route, records)
    exact = _prefer_stated(run, route, exact)
    if route.settlement and not exact:
        if translated := await _translated_city(run, route, records, size):
            return translated
        run.note("No exact match confirmed this municipality. Supply the region or local name.",
                 incomplete=True)
        return []
    if route.target and not exact and not loose and route.calls[0].provider == "photon":
        # The map index can return only local-script names; the geocoder lists the English one.
        for substitute in route.alternatives:
            for pick in await run.read(substitute, size, columns=route.fields):
                if pick.record.id not in seen:
                    seen.add(pick.record.id)
                    records.append(pick)
        exact, loose = _matches(route, records)
    if route.target and not exact and not loose:
        for pick in await _retry_spelling(run, route, size):
            if pick.record.id not in seen:
                seen.add(pick.record.id)
                records.append(pick)
        exact, loose = _matches(route, records)
    city_point: Pick | None = None
    if not exact and not loose and (found := await _endonym_networks(run, route, size)):
        picks, city_point, spelled = found
        records.extend(p for p in picks if p.record.id not in seen)
        exact, loose = _matches(route.model_copy(update={"target": spelled}), picks)
    if not exact and not loose:
        if route.target:
            run.note(
                f"No returned record names {route.target!r}. "
                "The source may list the place under a different name.",
                incomplete=True,
            )
        else:
            run.note("The lookup returned no usable records.", incomplete=True)
        return []
    selected = exact + loose if not route.unique else (exact or loose)
    if route.unique and len(selected) > 1:
        populated = [pick for pick in selected if _populated(pick)]
        if len(populated) == 1:
            selected = populated
        elif len({_locale(pick) for pick in selected}) == 1:
            # Same name and same surroundings: not distinguishable jurisdictions.
            run.note("Several map records carry this name. The leading record is cited.")
            selected = selected[:1]
        else:
            settled = [pick for pick in selected if _settled(pick)]
            if len(settled) != 1:
                run.note(
                    "Several places match this name. Supply the state or region.", incomplete=True
                )
                candidates = [pick.row() for pick in selected]
                for row in candidates:
                    for fact in row.fields.values():
                        fact.confidence = "candidate"
                return candidates
            selected = settled
    if route.demand or route.exclude:
        selected = _narrow(run, route, selected)
        if not selected:
            return []
    if route.calls[0].provider == "citybikes" and route.target and len(selected) > 1:
        # An operator covering many towns may have a metropolitan-level entry.
        # A locally scoped network is the more specific answer to a city question.
        frequency = Counter(fold(p.record.title) for p in records)
        selected.sort(key=lambda pick: frequency[fold(pick.record.title)])
        run.note(
            "Several networks serve this city. Names specific to the city in the returned "
            "directory window come first."
        )
    preferred = _preferred(route, selected)
    caps = [value for value in (route.limit, run.request.limit) if value]
    if caps:
        preferred = preferred[: min(caps)]
    if city_point is not None:
        return [_with_city_point(run, pick, city_point) for pick in preferred]
    if len(preferred) == 1:
        return [await _city_reference(run, route, preferred[0])]
    return [pick.row() for pick in preferred]


def _with_city_point(run: Run, network: Pick, point: Pick) -> Row:
    """Keep the directory's coordinates and the map's city point as two separate records."""
    row = network.row()
    other = point.row()
    names = ("title", "address", "latitude", "longitude")
    if not all(name in other.fields for name in names):
        return row
    row.fields.update({"map_" + name: other.fields[name] for name in names})
    row.links["map_point"] = Link(
        status="unresolved",
        reason="The directory lists its own point for the network. The map point is the "
        "city's. They share no registry identifier and are not merged.",
        fields=[*(name for name in names if name in row.fields), *("map_" + n for n in names)],
    )
    return row
