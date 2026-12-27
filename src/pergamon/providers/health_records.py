"""Which electronic health record system US clinicians, medical groups and hospitals use.

Three public sources, all without a login.

- Each year Medicare publishes which certified health software every reporting clinician named.
  The federal health IT office (ONC, now ASTP) posts it with the clinician's NPI. The files are too
  large to read for one question, so ``scripts/build_health_records.py`` prepares a small copy.
- Software developers have to publish the web addresses of their customers' systems. The Lantern
  project of the same office collects those lists every day. This module reads the newest file.
- CMS publishes the certification ID that each hospital reported. The ID says nothing by itself.
  Hospitals with one ID run the same certified products, so the developers' own lists name the
  system of the whole set once enough of its hospitals appear there.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import lzma
import re
import struct
import sys
from array import array
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from difflib import get_close_matches
from functools import cache
from importlib.resources import files
from typing import Any

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file
from pergamon.providers.cms_owners import _Name, _terms, _words
from pergamon.providers.state_option import State

CLINICIAN_FILE = "health_records_clinicians.bin.xz"
HOSPITAL_FILE = "health_records_hospitals.json.xz"

_RAW = "raw.githubusercontent.com"
_DAILY = f"https://{_RAW}/onc-healthit/onc-open-data/main/lantern-daily-data"
_REPOSITORY = "https://github.com/onc-healthit/onc-open-data"
_ONC_FILES = f"{_REPOSITORY}/tree/main/puf"
_LANTERN_PAGE = "https://lantern.healthit.gov/"
_HOSPITAL_PAGE = "https://data.cms.gov/provider-data/dataset/f4ga-b9gx"
_CHPL = "https://chpl.healthit.gov/#/resources/cms-lookup"
_MAX_DAILY_BYTES = 80_000_000
_DAYS_BACK = 8
_CACHE_SECONDS = 21_600
_ENDPOINT_COLUMNS = {
    "url", "api_information_source_name", "updated", "list_source", "api_developer_name",
}  # fmt: skip
_PARTIAL_LIST = re.compile(r"Subset of Organizations, see Lantern Website for full list:", re.I)

_SYSTEMS: dict[str, Any] = json.loads(
    files("pergamon.data").joinpath("health_records_systems.json").read_text("utf-8")
)
ADD_ONS = frozenset(_SYSTEMS["add_ons"])
HOSPITAL_FAMILIES = frozenset(_SYSTEMS["hospital_families"])
_FAMILY: dict[str, str] = {
    developer: name for name, one in _SYSTEMS["families"].items() for developer in one["developers"]
}
_ALIASES: dict[str, str] = {
    word: name
    for name, one in _SYSTEMS["families"].items()
    for word in (name.lower(), *one["words"])
}
_ALIAS_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in sorted(_ALIASES, key=len, reverse=True)) + r")\b"
)

Json = dict[str, JsonValue]


def record_system(developer: str) -> str:
    """One name for a system, however its developer is written and whoever owned it before."""
    if found := _FAMILY.get(developer):
        return found
    alias = _ALIAS_PATTERN.search(developer.lower())
    return _ALIASES[alias[0]] if alias else " ".join(developer.split())


_SHORT = (("CTR", "CENTER"), ("MED", "MEDICAL"), ("HOSP", "HOSPITAL"), ("ST", "SAINT"))


def name_key(name: str) -> str:
    """The same letters for ST. MARY'S MED CTR, INC and Saint Marys Medical Center."""
    text = re.sub(r"[^A-Z0-9 ]", " ", name.upper().replace("'", "").replace("&", " AND "))
    text = re.sub(r"\b(?:INC|LLC|LTD|CORP|THE|LP|L L C|CORPORATION)\b", " ", text)
    for short, full in _SHORT:
        text = re.sub(rf"\b{short}\b", full, text)
    return " ".join(text.split())


# The prepared clinician file


def pack_clinicians(years: Mapping[int, Mapping[str, Any]], read: str) -> bytes:
    """Header as JSON, then clinician numbers as gaps and group numbers, one byte lane at a time."""
    head: dict[str, Any] = {"read": read, "years": {}}
    body = b""
    for year, one in years.items():
        gaps = array("I", (b - a for a, b in zip((0, *one["npis"]), one["npis"], strict=False)))
        for lane in (gaps, one["members"]):
            raw = _little(lane).tobytes()
            body += b"".join(raw[n :: lane.itemsize] for n in range(lane.itemsize))
        head["years"][str(year)] = {
            "groups": one["groups"], "sets": one["sets"], "rows": len(one["npis"]),
        }  # fmt: skip
    text = json.dumps(head, separators=(",", ":")).encode()
    return struct.pack("<I", len(text)) + text + body


def _little(values: array[int]) -> array[int]:
    if sys.byteorder == "big":
        values = values[:]
        values.byteswap()
    return values


@dataclass(frozen=True, slots=True)
class _Set:
    """The certified products that one group named."""

    products: tuple[tuple[str, str], ...]
    systems: tuple[str, ...]

    def data(self) -> Json:
        return {
            "record_systems": [*self.systems],
            "certified_products": [
                {"developer": developer, "product": product, "add_on": developer in ADD_ONS}
                for developer, product in self.products
            ],
        }


@dataclass(frozen=True, slots=True)
class _Group:
    """One reporting group in the file. The publisher gives it no name."""

    kind: str
    state: str
    size: int
    products: _Set


@dataclass(frozen=True, slots=True)
class _Year:
    year: int
    npis: array[int]
    members: array[int]
    groups: tuple[_Group, ...]

    def of(self, npi: int) -> list[int]:
        """The groups that reported for one clinician."""
        n = bisect_left(self.npis, npi)
        out = []
        while n < len(self.npis) and self.npis[n] == npi:
            out.append(self.members[n])
            n += 1
        return out


@dataclass(frozen=True, slots=True)
class _Clinicians:
    read: str
    years: tuple[_Year, ...]  # Newest first.

    def by_group(self) -> dict[int, list[int]]:
        newest = self.years[0]
        out: dict[int, list[int]] = defaultdict(list)
        for npi, group in zip(newest.npis, newest.members, strict=True):
            out[group].append(npi)
        return out


def _unpack(data: bytes) -> _Clinicians:
    size = struct.unpack_from("<I", data)[0]
    head = json.loads(data[4 : 4 + size])
    at = 4 + size
    years = []
    for year, one in head["years"].items():
        lanes: list[array[int]] = []
        for code in ("I", "H"):
            lane = array(code)
            raw = bytearray(one["rows"] * lane.itemsize)
            for n in range(lane.itemsize):
                raw[n :: lane.itemsize] = data[at : at + one["rows"]]
                at += one["rows"]
            lane.frombytes(bytes(raw))
            lanes.append(_little(lane))
        total = 0
        for n, gap in enumerate(lanes[0]):
            total += gap
            lanes[0][n] = total
        sets = [
            _Set(
                tuple((developer, product) for developer, product in products),
                tuple(
                    dict.fromkeys(
                        record_system(developer)
                        for developer, _ in products
                        if developer and developer not in ADD_ONS
                    )
                ),
            )
            for products in one["sets"]
        ]
        groups = tuple(_Group(kind, st, n, sets[s]) for kind, st, n, s in one["groups"])
        years.append(_Year(int(year), lanes[0], lanes[1], groups))
    if at != len(data):
        raise ValueError("The prepared clinician file has a different size than its header says")
    return _Clinicians(head["read"], tuple(sorted(years, key=lambda y: -y.year)))


@cache
def _clinicians() -> _Clinicians:
    packed = files("pergamon.data").joinpath(CLINICIAN_FILE).read_bytes()
    out = _unpack(lzma.decompress(packed))
    free_memory()
    return out


@cache
def _changes() -> dict[int, tuple[dict[str, int], int]]:
    """For every group of the newest year, what its clinicians reported the year before."""
    kept = _clinicians()
    before = kept.years[1]
    out: dict[int, tuple[dict[str, int], int]] = {}
    for group, npis in kept.by_group().items():
        systems: Counter[str] = Counter()
        seen = 0
        for npi in npis:
            if found := {s for g in before.of(npi) for s in before.groups[g].products.systems}:
                seen += 1
                systems.update(found)
        out[group] = dict(systems.most_common()), seen
    return out


def _changed(group: int) -> bool | None:
    """Whether most of its clinicians named other systems the year before. None if unknown."""
    systems, seen = _changes()[group]
    now = _clinicians().years[0].groups[group].products.systems
    if not seen or not now:
        return None
    return max((systems.get(name, 0) for name in now), default=0) * 2 < seen


@dataclass(frozen=True, slots=True)
class PracticeSystem:
    """The record system of one practice, read from the clinicians who bill for it."""

    systems: tuple[str, ...]
    matched: int
    in_group: int
    group_size: int
    year: int

    def data(self) -> Json:
        return {
            "record_systems": [*self.systems],
            "year": self.year,
            "clinicians_in_that_report": self.in_group,
            "reporting_group_size": self.group_size,
            "source": _ONC_FILES + f"/{self.year}",
        }


def practice_system(
    npis: Iterable[str | int], size: int | None = None, *, year: int = 0
) -> PracticeSystem | None:
    """The system of the reporting group that most of these clinicians belong to.

    One clinician can also work for a hospital that reports its own system. So the answer needs one
    group that holds a third of the practice, and at least two people unless the practice is one.
    ``year`` counts back from the newest file.
    """
    kept = _clinicians().years[year]
    people = {int(npi) for npi in npis}
    count: Counter[int] = Counter()
    matched = 0
    for npi in people:
        groups = set(kept.of(npi))
        matched += bool(groups)
        count.update(groups)
    if not count:
        return None
    total = size or len(people)
    best, members = max(count.items(), key=lambda one: (one[1], -kept.groups[one[0]].size))
    group = kept.groups[best]
    if members * 3 < total or (members < 2 and total > 1) or not group.products.systems:
        return None
    return PracticeSystem(group.products.systems, matched, members, group.size, kept.year)


# Options

_LIMIT = Field(default=20, ge=1, le=100, description="Rows to return.")
_OFFSET = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")
_SYSTEM = Field(
    default=None,
    min_length=2,
    max_length=80,
    description=(
        "Record system or its developer, such as Epic, Cerner, athenahealth, eClinicalWorks, "
        "NextGen or MEDITECH."
    ),
)


def earlier_system(npis: Iterable[str | int]) -> PracticeSystem | None:
    """The newest answer from the files before the newest one."""
    people = list(npis)
    years = range(1, len(_clinicians().years))
    return next((found for n in years if (found := practice_system(people, year=n))), None)


def resolve_system(text: str) -> str:
    """The name used here for a system that the caller wrote in any common way."""
    known = _all_systems()
    folded = " ".join(text.lower().split())
    if alias := _ALIAS_PATTERN.search(folded):
        return _ALIASES[alias[0]]
    starts = [name for name in known if name.lower().startswith(folded)]
    inside = starts or [name for name in known if folded in name.lower()]
    if len(inside) == 1 or (inside and inside[0].lower() == folded):
        return inside[0]
    close = inside or get_close_matches(text, known, n=6, cutoff=0.5) or list(_SYSTEMS["families"])
    raise InvalidOptions(f"No record system here is called {text}. Use one of: {'; '.join(close)}")


@cache
def _all_systems() -> tuple[str, ...]:
    seen = dict.fromkeys(_SYSTEMS["families"])
    for year in _clinicians().years:
        for group in year.groups:
            seen |= dict.fromkeys(group.products.systems)
    return tuple(seen)


class ClinicianLookup(BaseModel, extra="forbid", str_strip_whitespace=True):
    npis: list[str] = Field(
        min_length=1,
        max_length=500,
        description=(
            "10-digit National Provider Identifiers of clinicians. For a clinic or group, give all "
            "of its clinicians, from cms-provider-metrics practice_clinicians.list or npi."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @field_validator("npis", mode="before")
    @classmethod
    def _one(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value

    @field_validator("npis")
    @classmethod
    def _digits(cls, value: list[str]) -> list[str]:
        for npi in value:
            if not re.fullmatch(r"[12]\d{9}", npi):
                raise ValueError(f"{npi} is not an NPI, which has 10 digits and starts with 1 or 2")
        return list(dict.fromkeys(value))


class GroupSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    system: str | None = _SYSTEM
    state: State | None = None
    min_clinicians: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest clinicians in the reporting group."
    )
    max_clinicians: int | None = Field(
        default=None, ge=1, le=100_000, description="Most clinicians in the reporting group."
    )
    changed: bool | None = Field(
        default=None,
        description=(
            "true for groups whose clinicians mostly named another system the year before. Some "
            "of these groups were bought by a larger one."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> GroupSearch:
        if not (self.system or self.state or self.changed):
            raise ValueError("Give a system, a state or changed")
        low, high = self.min_clinicians, self.max_clinicians
        if low and high and low > high:
            raise ValueError("min_clinicians is more than max_clinicians")
        return self


class HospitalSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None, min_length=2, max_length=120, description="Words in the hospital name."
    )
    state: State | None = None
    city: str | None = Field(default=None, min_length=2, max_length=60, description="City name.")
    ccn: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6}$",
        description="CMS Certification Number, also called the Medicare provider number.",
    )
    system: str | None = _SYSTEM
    known_only: bool = Field(
        default=False, description="Leave out hospitals whose system these sources do not show."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> HospitalSearch:
        if not any((self.query, self.state, self.city, self.ccn, self.system)):
            raise ValueError("Give a query, state, city, ccn or system")
        return self


class OrganizationSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="Name of the clinic, group, hospital or nursing home, such as OrthoCarolina.",
    )
    system: str | None = _SYSTEM
    limit: int = _LIMIT
    offset: int = _OFFSET


# The daily list of customer systems


@dataclass(frozen=True, slots=True)
class _Endpoint:
    names: tuple[str, ...]
    partial: bool
    developer: str
    url: str
    updated: str
    list_source: str


def _endpoints(content: bytes) -> list[_Endpoint]:
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig")))
        missing = _ENDPOINT_COLUMNS - set(reader.fieldnames or ())
        if missing:
            raise UpstreamError(f"The Lantern daily file has no column {sorted(missing)[0]}")
        out = []
        for row in reader:
            text, partial = _PARTIAL_LIST.subn("", row["api_information_source_name"] or "")
            names = tuple(" ".join(name.split()) for name in text.split(";") if name.strip())
            developer = " ".join((row["api_developer_name"] or "").split())
            if names and developer:
                out.append(
                    _Endpoint(
                        names, bool(partial), sys.intern(developer), row["url"] or "",
                        sys.intern((row["updated"] or "").split(" ")[0]),
                        sys.intern(row["list_source"] or ""),
                    )
                )  # fmt: skip
    except (UnicodeDecodeError, csv.Error) as exc:
        raise UpstreamError("The Lantern daily file is not a readable CSV file") from exc
    if len(out) < 100:
        raise UpstreamError(f"The Lantern daily file has only {len(out)} named systems")
    return out


def _us_day(text: str) -> str | None:
    try:
        return datetime.strptime(text, "%m/%d/%y").date().isoformat()
    except ValueError:
        return None


_NOT_CURRENT = (
    "Each clinician named this software for the reporting year, so a later change is missing."
)
_MISSING = (
    "Clinicians and groups that Medicare excused from this report, or that see few Medicare "
    "patients, are not in the file. That says nothing about their system."
)
_BASIS = {
    "developer_list": "The developer's own published list names this hospital.",
    "same_certification_id": (
        "Hospitals or health systems that reported the same certification ID appear in this "
        "developer's list. One ID stands for one set of certified products. No source states this "
        "for the hospital itself. In a test it agreed for 378 of 397 hospitals."
    ),
    "developer_list_and_certification_id": (
        "The developer's list names this hospital, and hospitals with the same certification ID "
        "are in the same list."
    ),
}


class HealthRecordsAdapter(SourceAdapter):
    provider_id = "health-record-systems"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_CACHE_SECONDS)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Health record systems of US clinics and hospitals",
            description=(
                "Which electronic health record system (EHR, EMR) a US clinician, medical group, "
                "clinic or hospital uses, such as Epic, Oracle Health (Cerner), athenahealth, "
                "eClinicalWorks or MEDITECH. From federal files of certified health software, with "
                "the year or day of each fact."
            ),
            homepage=_REPOSITORY,
            license="Public use, as the publisher states. US government data",
            attribution=(
                "Office of the National Coordinator for Health Information Technology (ASTP/ONC) "
                "and Centers for Medicare & Medicaid Services"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.search",
                    summary=(
                        "Find which health record system a clinic, medical group, hospital or "
                        "nursing home runs, by name, from the customer lists that software "
                        "developers publish every day."
                    ),
                    input_model=OrganizationSearch,
                ),
                CapabilityDescriptor(
                    id="hospitals.search",
                    summary=(
                        "List US hospitals with their health record system (EHR) by state, city, "
                        "name or system, with the basis for each answer."
                    ),
                    input_model=HospitalSearch,
                ),
                CapabilityDescriptor(
                    id="groups.search",
                    summary=(
                        "List medical groups that reported an EHR such as eClinicalWorks or "
                        "athenahealth, by state and size, and groups that changed systems. Gives "
                        "clinician NPIs in place of group names."
                    ),
                    input_model=GroupSearch,
                ),
                CapabilityDescriptor(
                    id="clinicians.lookup",
                    summary=(
                        "Look up the EHR that doctors and other clinicians reported to Medicare, "
                        "by NPI. Give every NPI of a clinic to learn the system of the clinic."
                    ),
                    input_model=ClinicianLookup,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, OrganizationSearch):
            return await self._organizations(options)
        if isinstance(options, HospitalSearch):
            return await asyncio.to_thread(self._hospitals, options)
        if isinstance(options, GroupSearch):
            return await asyncio.to_thread(self._groups, options)
        if isinstance(options, ClinicianLookup):
            return await asyncio.to_thread(self._lookup, options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    # Clinicians and groups

    def _lookup(self, options: ClinicianLookup) -> AdapterResult:
        kept = _clinicians()
        rows: list[JsonValue] = []
        people: list[Primitive] = []
        found = [npi for npi in options.npis if any(year.of(int(npi)) for year in kept.years)]
        page = found[options.offset : options.offset + options.limit]
        for npi in page:
            reports: list[JsonValue] = []
            for year in kept.years:
                for number in year.of(int(npi)):
                    group = year.groups[number]
                    reports.append(
                        {
                            "year": year.year,
                            **group.products.data(),
                            "reported_as": group.kind,
                            "group_state": group.state or None,
                            "group_clinicians": group.size,
                            "url": f"{_ONC_FILES}/{year.year}",
                        }
                    )
            newest = kept.years[0].of(int(npi))
            systems = dict.fromkeys(
                s for g in newest for s in kept.years[0].groups[g].products.systems
            )
            rows.append({"npi": npi, "record_systems": [*systems], "reports": reports})
            people.append(
                Person(
                    id=f"{self.provider_id}:{npi}",
                    provider=self.provider_id,
                    title=f"Clinician {npi}",
                    name=f"Clinician {npi}",
                    summary=(
                        f"Reported {' and '.join(systems)} for {kept.years[0].year}"
                        if systems
                        else f"No record system reported for {kept.years[0].year}"
                    ),
                    url=f"{_ONC_FILES}/{kept.years[0].year}",
                    identifiers={"npi": npi},
                    attributes={"record_systems": [*systems], "year": kept.years[0].year},
                )
            )
        several = len(options.npis) > 1
        together = practice_system(options.npis) if several else None
        earlier = earlier_system(options.npis) if several and together is None else None
        not_found = [npi for npi in options.npis if npi not in set(found)]
        note = f"{_NOT_CURRENT} {_MISSING}"
        if not_found:
            note += (
                " For those not found, cms-hospital-affiliations affiliations.search shows the "
                "hospitals where they work, and hospitals.search the systems of those hospitals."
            )
        return self._local(
            {
                "clinicians": rows,
                "asked": len(options.npis),
                "found": len(found),
                "not_found": [*not_found],
                "practice": together.data() if together else None,
                "practice_the_year_before": earlier.data() if earlier else None,
                "practice_note": _practice_note(options.npis, together, earlier),
                "note": note,
                "files_read": kept.read,
            },
            [f"{_ONC_FILES}/{year.year}" for year in kept.years],
            people,
            options.offset,
            len(page),
            len(found),
        )

    def _groups(self, options: GroupSearch) -> AdapterResult:
        kept = _clinicians()
        newest = kept.years[0]
        system = resolve_system(options.system) if options.system else None
        chosen = [
            n
            for n, group in enumerate(newest.groups)
            if (system is None or system in group.products.systems)
            and (options.state is None or group.state == options.state)
            and (options.min_clinicians is None or group.size >= options.min_clinicians)
            and (options.max_clinicians is None or group.size <= options.max_clinicians)
            and (options.changed is None or _changed(n) is options.changed)
        ]
        chosen.sort(key=lambda n: (-newest.groups[n].size, n))
        page = chosen[options.offset : options.offset + options.limit]
        wanted = set(page)
        members: dict[int, list[int]] = defaultdict(list)
        for npi, number in zip(newest.npis, newest.members, strict=True):
            if number in wanted:
                members[number].append(npi)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        url = f"{_ONC_FILES}/{newest.year}"
        for n in page:
            group = newest.groups[n]
            before, seen = _changes()[n]
            rows.append(
                {
                    "state": group.state or None,
                    "clinicians": group.size,
                    "clinicians_in_file": len(members[n]),
                    "reported_as": group.kind,
                    "year": newest.year,
                    **group.products.data(),
                    "changed_system": _changed(n),
                    "systems_the_year_before": {**before},
                    "clinicians_seen_the_year_before": seen,
                    "sample_npis": [str(npi) for npi in members[n][:10]],
                    "url": url,
                }
            )
            name = f"Medical group of {group.size:,} clinicians in {group.state or 'the US'}"
            items.append(
                Organization(
                    id=f"{self.provider_id}:group-{newest.year}-{n}",
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    summary=f"Reported {' and '.join(group.products.systems) or 'no system'}",
                    url=url,
                    location=group.state or None,
                    industry="Medical practice",
                    attributes={
                        "record_systems": [*group.products.systems],
                        "clinicians": group.size,
                        "year": newest.year,
                        "sample_npis": [str(npi) for npi in members[n][:3]],
                    },
                )
            )
        return self._local(
            {
                "groups": rows,
                "system": system,
                "total": len(chosen),
                "clinicians_in_these_groups": sum(newest.groups[n].size for n in chosen),
                "note": (
                    "The publisher leaves out group names. To name a group, look up two of its "
                    "sample_npis in cms-provider-metrics clinicians.search or in npi, and take "
                    "the practice they share. A group with more than one record system does not "
                    f"say who uses which. {_NOT_CURRENT} {_MISSING}"
                ),
                "files_read": kept.read,
            },
            [url],
            items,
            options.offset,
            len(page),
            len(chosen),
        )

    # Hospitals

    def _hospitals(self, options: HospitalSearch) -> AdapterResult:
        read, hospitals = _hospital_file()
        system = resolve_system(options.system) if options.system else None
        if system and system not in HOSPITAL_FAMILIES:
            raise InvalidOptions(
                f"No hospital here is matched to {system}. Use one of: "
                f"{'; '.join(sorted(HOSPITAL_FAMILIES))}. For clinics use groups.search or "
                "organizations.search"
            )
        terms = _terms(options.query) if options.query else []
        city = name_key(options.city) if options.city else None
        ccn = options.ccn.upper() if options.ccn else None
        placed = [
            row
            for row in hospitals
            if (options.state is None or row["state"] == options.state)
            and (city is None or name_key(row["city"]) == city)
            and (ccn is None or row["ccn"] == ccn)
            and (not terms or all(t.starts(_Name.of(row["name"], row["city"])) for t in terms))
        ]
        if ccn and not placed:
            raise ResourceNotFound(
                f"{ccn} is not in this CMS list of hospitals. It holds acute care and critical "
                "access hospitals"
            )
        chosen = [row for row in placed if system is None or row["system"] == system]
        if options.known_only:
            chosen = [row for row in chosen if row["system"]]
        chosen.sort(key=lambda row: (row["state"], row["name"], row["ccn"]))
        page = chosen[options.offset : options.offset + options.limit]
        rows = [_hospital(row, read) for row in page]
        note = (
            "The certification ID is what the hospital reported to CMS for the period. "
            "record_system is null when these sources do not show it. To check an ID, enter it at "
            f"{_CHPL}."
        )
        if system:
            unknown = sum(row["system"] is None for row in placed)
            note += f" {unknown:,} other hospitals in the same search have no known system."
        return self._local(
            {
                "hospitals": [*rows],
                "system": system,
                "total": len(chosen),
                "systems": dict(
                    Counter(row["system"] or "not shown" for row in placed).most_common()
                ),
                "note": note,
                "files_read": read,
            },
            [_HOSPITAL_PAGE, _REPOSITORY],
            [self._hospital_item(row) for row in rows],
            options.offset,
            len(page),
            len(chosen),
        )

    def _hospital_item(self, row: Json) -> Primitive:
        place = ", ".join(str(row[k]) for k in ("city", "state") if row[k])
        system = row["record_system"]
        return Organization(
            id=f"{self.provider_id}:hospital-{row['ccn']}",
            provider=self.provider_id,
            title=str(row["name"]),
            name=str(row["name"]),
            summary=f"Record system: {system or 'not shown by these sources'}",
            url=str(row["url"]),
            identifiers={"ccn": str(row["ccn"])},
            location=place or None,
            industry="Hospital",
            attributes={
                k: row[k] for k in ("record_system", "basis", "certification_id", "period_end")
            },
        )

    # The daily list

    async def _daily(self) -> tuple[date, BulkFile, list[_Endpoint]]:
        today = datetime.now(UTC).date()

        async def build() -> tuple[date, BulkFile, list[_Endpoint]]:
            for back in range(_DAYS_BACK):
                day = today - timedelta(days=back)
                url = f"{_DAILY}/{day:%Y/%B/%m_%d_%Y}endpointdata.csv"
                try:
                    file = await read_file(
                        self._http,
                        self._settings,
                        provider=self.provider_id,
                        url=url,
                        allowed_hosts=(_RAW,),
                        max_bytes=_MAX_DAILY_BYTES,
                    )
                except UpstreamError as exc:
                    if exc.upstream_status == 404:  # Not posted yet, or a day without a file.
                        continue
                    raise
                rows = await asyncio.to_thread(_endpoints, file.content)
                free_memory()
                return day, BulkFile(b"", file.source_url, file.fetched_at, file.modified), rows
            raise UpstreamError(
                f"The publisher has posted no Lantern file in the last {_DAYS_BACK} days"
            )

        return await self._memory.remember("daily", build)

    async def _organizations(self, options: OrganizationSearch) -> AdapterResult:
        system = resolve_system(options.system) if options.system else None
        terms = _terms(options.query)
        day, file, endpoints = await self._daily()
        asked = _words(options.query)
        found: dict[tuple[str, str], tuple[tuple[int, int, str], list[_Endpoint], str]] = {}

        def match() -> None:
            for one in endpoints:
                family = record_system(one.developer)
                if system and family != system:
                    continue
                for name in one.names:
                    names = _Name.of(name)
                    if not all(term.starts(names) for term in terms):
                        continue
                    exact = 0 if _words(name) == asked else 1
                    order = (exact, min(len(one.names), 2), name)
                    key = (name.upper(), family)
                    kept = found.get(key)
                    if kept is None:
                        found[key] = (order, [one], name)
                    else:
                        best = min(order, kept[0])
                        rows = [one, *kept[1]] if best != kept[0] else [*kept[1], one]
                        found[key] = (best, rows, kept[2])

        await asyncio.to_thread(match)
        ranked = sorted(found.items(), key=lambda item: item[1][0])
        page = ranked[options.offset : options.offset + options.limit]
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for (_, family), (_, hits, name) in page:
            first = hits[0]
            own = len(first.names) == 1 and not first.partial
            row: Json = {
                "name": name,
                "record_system": family,
                "developer": first.developer,
                "listed_as": "customer" if own else "one_of_several_places",
                "places_in_that_entry": None if first.partial else len(first.names),
                "listed_with": [*[other for other in first.names if other != name][:5]],
                "endpoint": first.url,
                "endpoint_count": len(hits),
                "last_checked": _us_day(first.updated),
                "developer_list": first.list_source or None,
                "url": first.list_source or file.source_url,
            }
            rows.append(row)
            items.append(
                Organization(
                    id=f"{self.provider_id}:{family}:{name}".lower().replace(" ", "-"),
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    summary=f"Listed by {first.developer}",
                    url=str(row["url"]),
                    industry="Health care",
                    attributes={
                        k: row[k]
                        for k in ("record_system", "listed_as", "last_checked", "endpoint")
                    },
                )
            )
        end = options.offset + len(page)
        return AdapterResult(
            data={
                "organizations": rows,
                "total": len(ranked),
                "file_day": day.isoformat(),
                "note": (
                    "customer means that the developer lists this name by itself. "
                    "one_of_several_places means that the name is a place where some customer's "
                    "clinicians work, so a hospital or nursing home there may use another system. "
                    "Lists give no address, so check that the name is your organization. An old "
                    "system can stay listed after a move. No match does not mean no system: "
                    "large groups are often listed under a health system's name."
                ),
            },
            source_urls=[file.source_url],
            page=Page(next_cursor=str(end) if end < len(ranked) else None, total=len(ranked)),
            primitives=items,
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    def _local(
        self,
        data: dict[str, JsonValue],
        urls: list[str],
        items: Sequence[Primitive],
        offset: int,
        shown: int,
        total: int,
    ) -> AdapterResult:
        end = offset + shown
        return AdapterResult(
            data=data,
            source_urls=urls,
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            primitives=[*items],
        )


def _practice_note(
    npis: Sequence[str], together: PracticeSystem | None, earlier: PracticeSystem | None
) -> str | None:
    if len(npis) < 2:
        return None
    if together:
        return (
            f"For {together.year}, {together.in_group} of the {len(npis)} clinicians reported "
            f"through one group of {together.group_size:,}, which named this software."
        )
    years = _clinicians().years
    newest = years[0]
    counts = Counter(group for npi in npis for group in set(newest.of(int(npi))))
    most = max(counts.values(), default=0)
    note = (
        f"For {newest.year} no group that names a record system holds a third of these {len(npis)} "
        f"clinicians. The most who reported through one group are {most}. Each clinician may have "
        "reported through another employer."
    )
    if earlier:
        return (
            f"{note} For {earlier.year}, {earlier.in_group} of the {len(npis)} reported through "
            f"one group of {earlier.group_size:,}, which named {' and '.join(earlier.systems)}. "
            "The practice may have changed its software or owner since then. Check its own site."
        )
    return f"{note} The file for {years[-1].year} does not show the system of this practice either."


@cache
def _hospital_file() -> tuple[str, list[dict[str, Any]]]:
    packed = files("pergamon.data").joinpath(HOSPITAL_FILE).read_bytes()
    data = json.loads(lzma.decompress(packed))
    return data["read"], data["hospitals"]


def _hospital(row: dict[str, Any], read: str) -> Json:
    def day(text: str) -> str | None:
        found = re.fullmatch(r"(\d\d)/(\d\d)/(\d{4})", text)
        return f"{found[3]}-{found[1]}-{found[2]}" if found else None

    basis = row["basis"]
    out: Json = {
        "ccn": row["ccn"],
        "name": row["name"],
        "street": row["street"],
        "city": row["city"],
        "state": row["state"],
        "zip": row["zip"],
        "county": row["county"],
        "phone": row["phone"],
        "record_system": row["system"],
        "basis": basis,
        "basis_note": _BASIS.get(basis) if basis else None,
        "names_that_support_it": row["agreeing"],
        "names_against_it": row["disagreeing"],
        "certification_id": row["certification_id"],
        "hospitals_with_that_id": row["shared_by"],
        "period_start": day(row["period"][0]),
        "period_end": day(row["period"][1]),
        "source_read": read,
        "url": _HOSPITAL_PAGE,
    }
    if len(row["named_by"]) > 1:
        out["listed_by_several"] = row["named_by"]
        out["listed_by_several_note"] = (
            "More than one developer lists a hospital of this name. One may be an old system."
        )
    return out


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [HealthRecordsAdapter(settings, http)]
