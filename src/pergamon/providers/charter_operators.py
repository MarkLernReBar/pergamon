"""Air carriers with a Part 135 certificate and every aircraft on it, from the FAA's own list.

Part 135 covers charter, air taxi, air ambulance and small cargo flights. The FAA publishes one
Excel file with a row per aircraft. It names who may fly the aircraft, while the FAA register names
who owns it, which is often a bank or a trust. The file has no address.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import NamedTuple, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.rental_managers import _kind
from pergamon.providers.workbook_rows import sheet_rows

HOST = "www.faa.gov"
FILE = (
    f"https://{HOST}/about/officeorg/headquartersoffices/avs/"
    "faa-certificated-aircraft-operators-legal-part-135-holders.xlsx"
)
_PROVIDER = "faa-charter-operators"
_COLUMNS = ("CFR", "CHDO", "DSGN", "Name", "Aircraft M/M/S", "Registration No.", "Serial No.")
_MAX_BYTES = 20_000_000
# The file named 1,795 operators in December 2026.
_LEAST_OPERATORS = 500


class OperatorSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Search charter, air taxi, air ambulance and small cargo operators."""

    name: str | None = Field(
        default=None, min_length=2, max_length=120, description="Part of the operator's name."
    )
    tail_number: str | None = Field(
        default=None, pattern=r"^[Nn]?[0-9][0-9A-Za-z]{0,4}$", description="Such as N123AB."
    )
    model: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="Part of the FAA model code. PC-12 is a Pilatus, CE- is a Cessna, BHT- is a "
        "Bell helicopter. With a model, aircraft counts and limits cover that model only.",
    )
    min_aircraft: int | None = Field(default=None, ge=0, le=10_000)
    max_aircraft: int | None = Field(default=None, ge=0, le=10_000)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=5_000)

    @model_validator(mode="after")
    def check_range(self) -> OperatorSearch:
        low, high = self.min_aircraft, self.max_aircraft
        if low is not None and high is not None and low > high:
            raise ValueError("min_aircraft is larger than max_aircraft")
        return self


class _Operator(NamedTuple):
    certificate: str
    name: str
    parts: tuple[str, ...]
    aircraft: Mapping[str, str]  # tail number to model


class _List(NamedTuple):
    operators: tuple[_Operator, ...]
    people: int
    published: str | None
    url: str


def parse_operators(content: bytes) -> tuple[list[_Operator], int]:
    """The companies in the file and how many private people it also names."""
    rows = sheet_rows(content, _COLUMNS, title="The FAA list of Part 135 operators")
    names: dict[str, str] = {}
    parts: dict[str, set[str]] = {}
    fleets: dict[str, dict[str, str]] = {}
    for row in rows:
        code = row["DSGN"]
        if not code or not row["Name"]:
            continue
        names.setdefault(code, row["Name"])
        parts.setdefault(code, set()).update(row["CFR"].split("/"))
        fleet = fleets.setdefault(code, {})
        # Some numbers have a remark behind them, such as Exclusive Use.
        if tail := row["Registration No."].upper().partition(" ")[0]:
            fleet[tail] = row["Aircraft M/M/S"]
    if len(names) < _LEAST_OPERATORS:
        raise UpstreamError("The FAA list of Part 135 operators is far shorter than usual")
    companies = [
        _Operator(code, name, tuple(sorted(parts[code])), fleets[code])
        for code, name in names.items()
        # The FAA writes a person as Surname, Given Name. An unclear name with a comma is one too.
        if (kind := _kind(name)) == "company" or kind == "unclear" and "," not in name
    ]
    return companies, len(names) - len(companies)


def _plain(text: str) -> str:
    return "".join(letter for letter in text.casefold() if letter.isalnum())


def _facts(operator: _Operator, model: str | None) -> dict[str, JsonValue]:
    fleet = _fleet(operator, model)
    models = Counter(fleet.values())
    return {
        "operator": operator.name,
        "certificate": operator.certificate,
        "certified_for": [f"Part {part}" for part in operator.parts],
        "aircraft": len(operator.aircraft),
        **({"aircraft_of_this_model": len(fleet)} if model else {}),
        "models": [{"model": name, "aircraft": count} for name, count in models.most_common(15)],
        "tail_numbers": cast(JsonValue, list(fleet)[:50]),
    }


def _fleet(operator: _Operator, model: str | None) -> Mapping[str, str]:
    if not model:
        return operator.aircraft
    asked = _plain(model)
    return {tail: name for tail, name in operator.aircraft.items() if asked in _plain(name)}


def _organization(facts: dict[str, JsonValue]) -> Primitive:
    name, code = str(facts["operator"]), str(facts["certificate"])
    return Organization(
        id=f"{_PROVIDER}:{code}",
        provider=_PROVIDER,
        title=name,
        name=name,
        industry="Charter and air taxi flights",
        identifiers={"faa_certificate": code},
        summary=f"FAA Part 135 operator with {facts['aircraft']} aircraft on its certificate.",
        attributes=facts,
    )


class CharterOperatorsAdapter(SourceAdapter):
    provider_id = _PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=_PROVIDER,
            name="FAA Charter Operators",
            description=(
                "Every charter, air taxi, air ambulance and small cargo operator with an FAA "
                "Part 135 certificate and all aircraft on it, by model and tail number."
            ),
            homepage=f"https://{HOST}/about/officeorg/headquartersoffices/avs",
            license="U.S. Government public domain",
            attribution="Federal Aviation Administration (FAA)",
            capabilities=(
                CapabilityDescriptor(
                    id="operators.search",
                    summary=(
                        "Find charter, air taxi, air ambulance and small cargo airlines with an "
                        "FAA Part 135 certificate by how many aircraft they operate, by model or "
                        "tail number."
                    ),
                    input_model=OperatorSearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"operators.search"}

    async def _list(self) -> _List:
        async def build() -> _List:
            file = await read_file(
                self._http,
                self._settings,
                provider=_PROVIDER,
                url=FILE,
                allowed_hosts=(HOST,),
                max_bytes=_MAX_BYTES,
                whole=True,
            )
            operators, people = await asyncio.to_thread(parse_operators, file.content)
            free_memory()
            published = file.modified.date().isoformat() if file.modified else None
            return _List(tuple(operators), people, published, file.source_url)

        return await self._memory.remember("operators", build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if not isinstance(options, OperatorSearch):
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        read = await self._list()
        found = _chosen(read.operators, options)
        rows = [
            _facts(operator, options.model)
            for operator in found[options.offset : options.offset + options.limit]
        ]
        end = options.offset + len(rows)
        return AdapterResult(
            data={
                "operators": list(rows),
                "count": len(rows),
                "total": len(found),
                "list_published": read.published,
                "private_people_left_out": read.people,
                "note": "Aircraft counts are the aircraft on the FAA certificate. The operator "
                "often leases or manages them for an owner. tail_numbers stops at 50. The list has "
                "no address and no flight schools. Scheduled airlines appear only when they also "
                "hold a Part 135 certificate.",
            },
            primitives=[_organization(row) for row in rows],
            source_urls=[read.url],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
        )


def _chosen(operators: Iterable[_Operator], options: OperatorSearch) -> list[_Operator]:
    name = _plain(options.name or "")
    tail = (options.tail_number or "").upper()
    tail = f"N{tail}" if tail and not tail.startswith("N") else tail
    low = options.min_aircraft if options.min_aircraft is not None else int(bool(options.model))
    high = options.max_aircraft
    found = []
    for operator in operators:
        size = len(_fleet(operator, options.model))
        if (
            name in _plain(operator.name)
            and (not tail or tail in operator.aircraft)
            and size >= low
            and (high is None or size <= high)
        ):
            found.append((-size, operator.name.casefold(), operator.certificate, operator))
    return [row[3] for row in sorted(found, key=lambda row: row[:3])]


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CharterOperatorsAdapter(settings, http)]
