"""Languages that people speak at home, and who needs an interpreter, by US place.

The Census Bureau posts each table of the American Community Survey as one sorted text file. Every
kind of place fills one block of the file, so this module asks for that block alone by its byte
offsets. The offsets belong to one yearly release. Every answer is checked against the size of the
file and the ids in it, so a changed file gives an error and never a wrong number.

``scripts/census_blocks.py`` prints the offsets for the next release.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast, get_args

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.cms_owners import _Name, _terms
from pergamon.providers.state_option import State

_HOST = "www2.census.gov"
_YEAR = 2024
_PERIOD = "2020 to 2024"
_BASE = f"https://{_HOST}/programs-surveys/acs/summary_file/{_YEAR}/table-based-SF"
_PEOPLE = f"{_BASE}/data/5YRData/acsdt5y{_YEAR}-c16001.dat"
_HOMES = f"{_BASE}/data/5YRData/acsdt5y{_YEAR}-c16002.dat"
_DETAIL = f"{_BASE}/data/5YRData/acsdt5y{_YEAR}-b16001.dat"
_NAMES = f"{_BASE}/documentation/Geos{_YEAR}5YR.txt"
_SIZES = {_PEOPLE: 70_921_995, _HOMES: 56_262_227, _DETAIL: 2_786_063, _NAMES: 90_707_242}
_ABOUT = "https://www.census.gov/programs-surveys/acs"
# The Census Bureau gives this in place of a margin for counts that it holds to a known total.
_NO_MARGIN = -555_555_555

Kind = Literal["us", "state", "county", "city", "metro", "zip", "school_district"]


@dataclass(frozen=True, slots=True)
class _Block:
    """One kind of place in the three files, as first byte and byte after the last."""

    prefixes: tuple[str, ...]
    rows: int
    people: tuple[int, int]
    homes: tuple[int, int]
    names: tuple[int, int]


_BLOCKS: dict[str, _Block] = {
    "state": _Block(("0400000US",), 52, (73_806, 94_447), (29_735, 38_123), (22_627, 26_824)),
    "county": _Block(
        ("0500000US",), 3_222, (286_273, 1_100_487), (117_870, 476_710), (94_244, 433_615)
    ),
    "city": _Block(
        ("1600000US",), 32_330, (37_055_581, 44_286_947), (41_275_424, 44_404_274),
        (73_227_446, 76_837_991),
    ),
    "metro": _Block(
        ("310M700US",), 935, (46_463_535, 46_729_169), (45_540_907, 45_657_286),
        (78_828_701, 78_929_178),
    ),
    "zip": _Block(
        ("860Z200US",), 33_772, (59_949_198, 67_706_797), (51_500_701, 54_846_581),
        (85_874_672, 88_981_696),
    ),
    "school_district": _Block(
        ("9500000US", "9600000US", "9700000US"), 13_380, (67_706_797, 70_921_995),
        (54_846_581, 56_262_227), (88_981_696, 90_707_242),
    ),
}  # fmt: skip
_US_PEOPLE, _US_HOMES, _US_DETAIL = (919, 1_454), (343, 551), (3_079, 4_673)
_STATE_DETAIL = (4_673, 63_747)

Language = Literal[
    "Spanish",
    "French, Haitian or Cajun",
    "German or other West Germanic",
    "Russian, Polish or other Slavic",
    "Other Indo-European",
    "Korean",
    "Chinese",
    "Vietnamese",
    "Tagalog",
    "Other Asian and Pacific Island",
    "Arabic",
    "Other and unspecified",
]
_LANGUAGES: tuple[str, ...] = cast(tuple[str, ...], get_args(Language))
_DETAILED = (
    "Spanish",
    "French (incl. Cajun)",
    "Haitian",
    "Italian",
    "Portuguese",
    "German",
    "Yiddish, Pennsylvania Dutch or other West Germanic languages",
    "Greek",
    "Russian",
    "Polish",
    "Serbo-Croatian",
    "Ukrainian or other Slavic languages",
    "Armenian",
    "Persian (incl. Farsi, Dari)",
    "Gujarati",
    "Hindi",
    "Urdu",
    "Punjabi",
    "Bengali",
    "Nepali, Marathi, or other Indic languages",
    "Other Indo-European languages",
    "Telugu",
    "Tamil",
    "Malayalam, Kannada, or other Dravidian languages",
    "Chinese (incl. Mandarin, Cantonese)",
    "Japanese",
    "Korean",
    "Hmong",
    "Vietnamese",
    "Khmer",
    "Thai, Lao, or other Tai-Kadai languages",
    "Other languages of Asia",
    "Tagalog (incl. Filipino)",
    "Ilocano, Samoan, Hawaiian, or other Austronesian languages",
    "Arabic",
    "Hebrew",
    "Amharic, Somali, or other Afro-Asiatic languages",
    "Yoruba, Twi, Igbo, or other languages of Western Africa",
    "Swahili or other languages of Central, Eastern, and Southern Africa",
    "Navajo",
    "Other Native languages of North America",
    "Other and unspecified languages",
)
# A language that shares its group in the tables for small places.
_IN_GROUP: dict[str, str] = {
    "french": "French, Haitian or Cajun", "haitian": "French, Haitian or Cajun",
    "creole": "French, Haitian or Cajun", "german": "German or other West Germanic",
    "yiddish": "German or other West Germanic", "russian": "Russian, Polish or other Slavic",
    "polish": "Russian, Polish or other Slavic", "ukrainian": "Russian, Polish or other Slavic",
    "serbo": "Russian, Polish or other Slavic", "mandarin": "Chinese", "cantonese": "Chinese",
    "filipino": "Tagalog", "portuguese": "Other Indo-European", "italian": "Other Indo-European",
    "hindi": "Other Indo-European", "urdu": "Other Indo-European", "bengali": "Other Indo-European",
    "punjabi": "Other Indo-European", "gujarati": "Other Indo-European",
    "nepali": "Other Indo-European", "persian": "Other Indo-European",
    "farsi": "Other Indo-European", "armenian": "Other Indo-European",
    "greek": "Other Indo-European", "japanese": "Other Asian and Pacific Island",
    "hmong": "Other Asian and Pacific Island", "khmer": "Other Asian and Pacific Island",
    "thai": "Other Asian and Pacific Island", "lao": "Other Asian and Pacific Island",
    "telugu": "Other Asian and Pacific Island", "tamil": "Other Asian and Pacific Island",
    "somali": "Other and unspecified", "amharic": "Other and unspecified",
    "swahili": "Other and unspecified", "hebrew": "Other and unspecified",
    "navajo": "Other and unspecified", "yoruba": "Other and unspecified",
}  # fmt: skip

Json = dict[str, JsonValue]


def _group(text: str) -> str | None:
    """The group of the tables that holds this language."""
    words = re.findall(r"[a-z]+", text.lower())
    joined = " ".join(words)
    for name in _LANGUAGES:
        if " ".join(re.findall(r"[a-z]+", name.lower())) == joined:
            return str(name)
    if len(words) == 1 and words[0].title() in _LANGUAGES:
        return str(words[0]).title()
    found = (_IN_GROUP[word] for word in words if word in _IN_GROUP)
    return next(found, None)


class AreaSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    kind: Kind = Field(
        default="county",
        description=(
            "Kind of place. zip is a Census area close to the ZIP code. us is the whole country."
        ),
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Place name, such as Harris County, Houston, or a 5-digit ZIP code.",
    )
    state: State | None = None
    geo_ids: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Census ids, such as 48201 for a county or 4823640 for a school district.",
    )
    language: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description=(
            "Rank by speakers of this language, such as Spanish, Vietnamese or Chinese. Small "
            "places have 12 groups, so Haitian Creole counts with French. For single languages "
            "use states.languages."
        ),
    )
    min_limited_english: int | None = Field(
        default=None,
        ge=1,
        description="Fewest people who speak English less than very well.",
    )
    sort: Literal[
        "limited_english", "limited_english_percent", "limited_english_households", "name"
    ] = Field(
        default="limited_english",
        description=(
            "Most people first, highest share of people first, most households first, or by name. "
            "Households are counted for all languages together."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=40_000, description="Rows to skip, for paging.")

    @field_validator("language")
    @classmethod
    def _known(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (found := _group(value)) is None:
            raise ValueError(f"{value} is not a language here. Use one of: {'; '.join(_LANGUAGES)}")
        return found

    @model_validator(mode="after")
    def check(self) -> AreaSearch:
        if self.language and self.sort == "limited_english_households":
            raise ValueError("Households have no count by language here. Leave language out")
        if self.kind in {"metro", "zip"} and self.state:
            raise ValueError(
                f"The file gives no state for a {self.kind}. Use query with the start of the name "
                "or ZIP code"
            )
        return self


class StateLanguages(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: State | None = Field(
        default=None, description="State, as two letters or its full name. Leave out for the US."
    )
    language: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="Rank the states by speakers of one language, such as Haitian or Somali.",
    )
    limit: int = Field(default=42, ge=1, le=60, description="Rows to return.")

    @model_validator(mode="after")
    def check(self) -> StateLanguages:
        if self.state and self.language:
            raise ValueError("Give a state for its languages, or a language to rank the states")
        return self


@dataclass(frozen=True, slots=True)
class _Count:
    people: int
    margin: int | None

    def data(self, name: str) -> Json:
        return {name: self.people, f"{name}_margin": self.margin}


@dataclass(frozen=True, slots=True)
class _Area:
    geo_id: str
    name: str
    state: str | None
    people: tuple[_Count, ...]
    homes: tuple[_Count, ...] | None

    def limited(self, language: str | None) -> _Count:
        """People who speak English less than very well."""
        if language:
            return self.people[4 + 3 * _LANGUAGES.index(language)]
        return _sum([self.people[4 + 3 * n] for n in range(len(_LANGUAGES))])

    def limited_homes(self) -> _Count:
        """Homes where nobody aged 14 or over speaks English very well."""
        return _sum([self.homes[n] for n in (3, 6, 9, 12)]) if self.homes else _sum([])

    def share(self, language: str | None) -> float | None:
        return _percent(self.limited(language).people, self.people[0].people)


def _percent(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def _sum(counts: Sequence[_Count]) -> _Count:
    """The Census Bureau's own rule for a sum: the root of the summed squares."""
    margins = [one.margin or 0 for one in counts]
    return _Count(sum(one.people for one in counts), round(math.hypot(*margins)))


def _counts(line: str, columns: int) -> tuple[str, tuple[_Count, ...]]:
    geo_id, *cells = line.split("|")
    if len(cells) != 2 * columns:
        raise UpstreamError("A row of the Census file has another number of columns than expected")
    try:
        numbers = [int(cell) for cell in cells]
    except ValueError as exc:
        raise UpstreamError("The Census file has a cell that is not a number") from exc
    pairs = zip(numbers[::2], numbers[1::2], strict=True)
    return geo_id, tuple(_Count(n, None if m == _NO_MARGIN else m) for n, m in pairs)


class CensusLanguagesAdapter(SourceAdapter):
    provider_id = "census-languages"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(7 * 86_400)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Languages spoken at home in US places (Census)",
            description=(
                "How many people speak Spanish, Chinese, Vietnamese, Arabic and other languages at "
                "home, and how many have limited English and may need an interpreter, for every US "
                "county, city, ZIP code, metro area, school district and state."
            ),
            homepage=_ABOUT,
            license="US government work",
            attribution="U.S. Census Bureau, American Community Survey 5-year estimates",
            capabilities=(
                CapabilityDescriptor(
                    id="areas.search",
                    summary=(
                        "Which languages are spoken in this county, city or school district, how "
                        "many people have limited English and need an interpreter, and which "
                        "places have the most?"
                    ),
                    input_model=AreaSearch,
                ),
                CapabilityDescriptor(
                    id="states.languages",
                    summary=(
                        "Rank 42 single languages in a state, or rank the states by speakers of "
                        "one language such as Haitian, Portuguese or Somali."
                    ),
                    input_model=StateLanguages,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, AreaSearch):
            return await self._areas(options)
        if isinstance(options, StateLanguages):
            return await self._states(options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    async def _lines(self, url: str, block: tuple[int, int]) -> list[str]:
        """The whole lines between two byte offsets of a file that has the expected size."""
        start, end = block
        result: HttpResult = await self._http.get(
            url,
            allowed_hosts=(_HOST,),
            headers={"Range": f"bytes={start}-{end - 1}", "Accept-Encoding": "identity"},
            timeout_seconds=120.0,
        )
        ensure_success(result, provider=self.provider_id)
        expected = f"bytes {start}-{end - 1}/{_SIZES[url]}"
        if result.status_code != 206 or result.header("content-range") != expected:
            raise UpstreamError(
                f"The Census Bureau replaced its {_YEAR} language file, so its places have moved. "
                "Pergamon needs an update"
            )
        if len(result.content) != end - start or not result.content.endswith(b"\n"):
            raise UpstreamError("The Census file ended in the middle of a row")
        try:
            return result.content.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            return result.content.decode("latin-1").splitlines()

    async def _kind(self, kind: Kind) -> list[_Area]:
        async def build() -> list[_Area]:
            if kind == "us":
                people, homes = await asyncio.gather(
                    self._lines(_PEOPLE, _US_PEOPLE), self._lines(_HOMES, _US_HOMES)
                )
                names: dict[str, tuple[str, str | None]] = {"0100000US": ("United States", None)}
                return _parse(people, homes, names, ("0100000US",), 1)
            block = _BLOCKS[kind]
            people, homes, places = await asyncio.gather(
                self._lines(_PEOPLE, block.people),
                self._lines(_HOMES, block.homes),
                self._lines(_NAMES, block.names),
            )
            return await asyncio.to_thread(
                _parse, people, homes, _place_names(places), block.prefixes, block.rows
            )

        return await self._memory.remember(kind, build)

    async def _areas(self, options: AreaSearch) -> AdapterResult:
        areas = await self._kind(options.kind)
        query, state = options.query, options.state
        if query and "," in query:
            head, _, tail = query.rpartition(",")
            words = " ".join(tail.replace(".", "").split())
            code = US_STATES.get(words.lower(), words.upper())
            if code in US_STATES.values() and options.kind not in {"metro", "zip"}:
                if state and state != code:
                    raise InvalidOptions(f"query names {code} but state is {state}")
                query, state = head, code
        found = [area for area in areas if state is None or area.state == state]
        if options.geo_ids:
            wanted = {one.rsplit("US", 1)[-1] for one in options.geo_ids}
            found = [area for area in found if area.geo_id.rsplit("US", 1)[-1] in wanted]
        if query and options.kind == "zip":
            digits = re.sub(r"\D", "", query)
            if not digits:
                raise InvalidOptions("For kind zip, query is a ZIP code or its first digits")
            found = [area for area in found if area.geo_id.rsplit("US", 1)[-1].startswith(digits)]
        elif query and options.kind != "us":
            terms = _terms(query)
            named = [(area, _Name.of(area.name)) for area in found]
            # Harris finds Harris County, and Harrison County only when there is no Harris.
            found = [area for area, name in named if all(term.whole(name) for term in terms)]
            found = found or [
                area for area, name in named if all(term.starts(name) for term in terms)
            ]
        language = options.language
        least = options.min_limited_english or 0
        found = [area for area in found if area.limited(language).people >= least]
        if options.sort == "name":
            found.sort(key=lambda area: area.name)
        elif options.sort == "limited_english_percent":
            found.sort(key=lambda area: (-(area.share(language) or 0), area.name))
        elif options.sort == "limited_english_households":
            found.sort(key=lambda area: (-area.limited_homes().people, area.name))
        else:
            found.sort(key=lambda area: (-area.limited(language).people, area.name))
        page = found[options.offset : options.offset + options.limit]
        rows = [_area_row(area, language) for area in page]
        note = (
            f"Survey estimates for {_PERIOD}, for people aged 5 and over. limited_english counts "
            "people who speak English less than very well. limited_english_households are homes "
            "where nobody aged 14 or over speaks English very well, the closest measure of who "
            "needs an interpreter. A margin is for 90 percent confidence. Treat a count smaller "
            "than its margin as unknown."
        )
        if options.kind == "county" and state in (None, "CT"):
            note += " Connecticut has planning regions in place of counties."
        if options.kind == "school_district":
            note += " Counts cover everyone who lives in the district and not only its pupils."
        end = options.offset + len(page)
        return AdapterResult(
            data={"areas": [*rows], "total": len(found), "language": language, "note": note},
            source_urls=[_PEOPLE, _HOMES],
            page=Page(next_cursor=str(end) if end < len(found) else None, total=len(found)),
            primitives=[
                self._observation(
                    f"{area.geo_id}:{language or 'all'}",
                    f"{language or 'All languages'}: limited English in {area.name}",
                    area.limited(language),
                    _PEOPLE,
                    {"place": area.name, "geo_id": area.geo_id, "percent": area.share(language)},
                )
                for area in page
            ],
            cache_ttl_seconds=86_400,
        )

    def _observation(
        self, key: str, title: str, count: _Count, url: str, more: dict[str, JsonValue]
    ) -> Primitive:
        return Observation(
            id=f"{self.provider_id}:{key}",
            provider=self.provider_id,
            title=title,
            metric="People who speak English less than very well",
            value=count.people,
            unit="people",
            url=url,
            dimensions={**more, "margin": count.margin, "period": _PERIOD},
        )

    async def _states(self, options: StateLanguages) -> AdapterResult:
        async def build() -> list[tuple[str, tuple[_Count, ...]]]:
            country, lines = await asyncio.gather(
                self._lines(_DETAIL, _US_DETAIL), self._lines(_DETAIL, _STATE_DETAIL)
            )
            out = [_counts(line, 2 + 3 * len(_DETAILED)) for line in (*country, *lines)]
            starts = [geo_id[:9] for geo_id, _ in out]
            if starts != ["0100000US", *["0400000US"] * 52]:
                raise UpstreamError("The Census file holds other places than expected")
            return out

        tables, states = await asyncio.gather(
            self._memory.remember("detail", build), self._kind("state")
        )
        names: dict[str, tuple[str, str | None]] = {a.geo_id: (a.name, a.state) for a in states}
        names["0100000US"] = ("United States", None)
        rows: list[tuple[str, str, str | None, str, _Count, _Count, int]] = []

        def add(geo_id: str, counts: tuple[_Count, ...], n: int) -> None:
            at = 2 + 3 * n
            place, code = names[geo_id]
            total = counts[0].people
            rows.append((geo_id, place, code, _DETAILED[n], counts[at], counts[at + 2], total))

        if options.language:
            n = _detailed(options.language)
            for geo_id, counts in tables[1:]:
                add(geo_id, counts, n)
        else:
            chosen = next(
                (one for one in tables if names[one[0]][1] == options.state), None
            )  # The United States comes first and has no state.
            if chosen is None:
                raise InvalidOptions(f"The Census file has no state {options.state}")
            for n in range(len(_DETAILED)):
                add(*chosen, n)
        rows.sort(key=lambda row: (-row[4].people, row[1]))
        page = rows[: options.limit]
        data: list[JsonValue] = [
            {
                "place": place,
                "state": code,
                "language": language,
                **speakers.data("speakers"),
                "speakers_percent": _percent(speakers.people, total),
                **limited.data("limited_english"),
                "period": _PERIOD,
                "url": _DETAIL,
            }
            for _, place, code, language, speakers, limited, total in page
        ]
        return AdapterResult(
            data={
                "languages": data,
                "total": len(rows),
                "note": (
                    f"Survey estimates for {_PERIOD}, for people aged 5 and over who speak the "
                    "language at home. limited_english speak English less than very well. The "
                    "Census Bureau publishes single languages for the US and states. For counties, "
                    "cities and school districts use areas.search with 12 groups."
                ),
            },
            source_urls=[_DETAIL],
            page=Page(total=len(rows)),
            primitives=[
                self._observation(
                    f"{geo_id}:{language}",
                    f"{language}: limited English in {place}",
                    limited,
                    _DETAIL,
                    {"place": place, "language": language, "speakers": speakers.people},
                )
                for geo_id, place, _, language, speakers, limited, _ in page
            ],
            cache_ttl_seconds=86_400,
        )


def _detailed(text: str) -> int:
    """The number of one of the 42 languages. Creole and Mandarin find their row too."""
    asked = {"creole": "haitian", "farsi": "persian", "filipino": "tagalog", "igbo": "yoruba"}
    words = [asked.get(word, word) for word in re.findall(r"[a-z]+", text.lower())]
    hits = [
        n
        for n, name in enumerate(_DETAILED)
        if any(word in re.findall(r"[a-z]+", name.lower()) for word in words if len(word) > 2)
        and not name.startswith("Other ")
    ]
    if "haitian" in words:
        hits = [_DETAILED.index("Haitian")]
    if len(hits) != 1:
        raise InvalidOptions(f"{text} is not one language here. Use one of: {'; '.join(_DETAILED)}")
    return hits[0]


def _place_names(lines: Sequence[str]) -> dict[str, tuple[str, str | None]]:
    out = {}
    for line in lines:
        cells = line.split("|")
        if len(cells) < 6:
            raise UpstreamError("The Census list of places has a row that is cut short")
        # The last cells are GEO_ID, NAME, BTTR, BTBG and TL_GEO_ID.
        name = cells[-4].replace("ZCTA5", "ZIP code area")
        out[cells[-5]] = name, None if cells[1] == "US" else cells[1]
    return out


def _parse(
    people: Sequence[str],
    homes: Sequence[str],
    names: dict[str, tuple[str, str | None]],
    prefixes: tuple[str, ...],
    rows: int,
) -> list[_Area]:
    households = dict(_counts(line, 14) for line in homes)
    out = []
    for line in people:
        geo_id, counts = _counts(line, 2 + 3 * len(_LANGUAGES))
        if geo_id not in names or not geo_id.startswith(prefixes):
            raise UpstreamError("The Census file holds other places than expected")
        out.append(_Area(geo_id, *names[geo_id], counts, households.get(geo_id)))
    if len(out) != rows:
        raise UpstreamError(f"The Census file has {len(out)} places where {rows} were expected")
    return out


def _area_row(area: _Area, language: str | None) -> Json:
    total = area.people[0].people
    groups: list[Json] = []
    for n, name in enumerate(_LANGUAGES):
        speakers, limited = area.people[2 + 3 * n], area.people[4 + 3 * n]
        if speakers.people:
            groups.append(
                {
                    "language": name,
                    **speakers.data("speakers"),
                    **limited.data("limited_english"),
                    "limited_english_percent": _percent(limited.people, total),
                }
            )
    groups.sort(key=lambda row: -cast(int, row["limited_english"]))
    out: Json = {
        "name": area.name,
        "state": area.state,
        "geo_id": area.geo_id.rsplit("US", 1)[-1] or "US",
        "people_5_and_over": total,
        "english_only": area.people[1].people,
        "other_language_percent": _percent(total - area.people[1].people, total),
        **area.limited(None).data("limited_english"),
        "limited_english_percent": area.share(None),
        "languages": [*groups],
    }
    if area.homes:
        limited = area.limited_homes()
        out |= {
            "households": area.homes[0].people,
            **limited.data("limited_english_households"),
            "limited_english_households_percent": _percent(limited.people, area.homes[0].people),
        }
    if language:
        out["asked_language"] = {
            "language": language,
            **area.limited(language).data("limited_english"),
            "limited_english_percent": area.share(language),
        }
    return out | {"period": _PERIOD, "url": _PEOPLE}


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CensusLanguagesAdapter(settings, http)]
