"""FDA inspections, their results and the rules that inspectors cited.

The Food and Drug Administration (FDA) publishes its inspections on a dashboard that runs on Qlik.
The dashboard has no file address: its export button asks the Qlik engine over a WebSocket. Every
visitor gets an anonymous session first, without an account. This reader asks the same engine for
the same published fields.

Two traps of the engine shape this module. A selection that matches nothing is dropped without an
error, so the table then holds every row. And selections belong to the session, not to the request.
So each call opens its own session and reads its selections back before it trusts a row.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator
from websockets.exceptions import WebSocketException

from pergamon.company_names import CANDIDATE_NOTE, WantedName
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HOST = "datadashboard.fda.gov"
_PAGE = f"https://{HOST}/oii/cd/inspections.htm"
_APPS = f"https://{HOST}/content/Apps/app.txt"
_SESSION = f"https://{HOST}/hdr/resources/js/qlik.js"
_FIRM = f"https://{HOST}/oii/firmprofile.htm?FEIi="
_TIMEOUT_SECONDS = 60.0
_REPLIES_PER_CALL = 50

Json = dict[str, JsonValue]
Product = Literal["food", "drugs", "devices", "biologics", "veterinary", "tobacco"]
Result = Literal["no_action", "voluntary_action", "official_action"]
_PRODUCTS: dict[Product, str] = {
    "food": "Food/Cosmetics",
    "drugs": "Drugs",
    "devices": "Devices",
    "biologics": "Biologics",
    "veterinary": "Veterinary",
    "tobacco": "Tobacco",
}
_RESULTS: dict[str, Result] = {
    "NAI": "no_action",
    "VAI": "voluntary_action",
    "OAI": "official_action",
}
_CODES = {name: code for code, name in _RESULTS.items()}
_SEVERITY = "Match([Classification Code],'NAI','VAI','OAI')"

_STATE = Field(
    default=None, pattern=r"^[A-Za-z]{2}$", description="Two letters. US places and territories."
)
_CITY = Field(default=None, min_length=2, max_length=60)
_FIRM_NAME = Field(
    default=None,
    min_length=2,
    max_length=100,
    description=(
        "Words that start words of the firm name, in any order. Punctuation, Inc or LLC and short "
        "forms such as Bros, Mfg and Co do not matter."
    ),
)
_FEI = Field(
    default=None,
    pattern=r"^\d{1,12}$",
    description="FDA Establishment Identifier (FEI) of one site, from any row of this source.",
)
_COUNTRY = Field(
    default=None, min_length=3, max_length=60, description="Country name in English, such as India."
)
_FROM = Field(default=None, description="Only inspections that ended on or after this date.")
_TO = Field(default=None, description="Only inspections that ended on or before this date.")
_IMPORTERS = Field(
    default=False,
    description=(
        "Leave out checks of the paperwork of food importers (FSVP), which are not visits to a "
        "plant."
    ),
)


class _Scope(BaseModel, extra="forbid", str_strip_whitespace=True):
    firm: str | None = _FIRM_NAME
    fei: str | None = _FEI
    state: str | None = _STATE
    city: str | None = _CITY
    country: str | None = _COUNTRY
    product: Product | None = Field(
        default=None, description="Center that ran the inspection. food includes cosmetics."
    )
    ended_from: date | None = _FROM
    ended_to: date | None = _TO
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=50_000)

    @model_validator(mode="after")
    def check(self) -> _Scope:
        if self.ended_from and self.ended_to and self.ended_from > self.ended_to:
            raise ValueError("ended_from is after ended_to")
        for label in ("firm", "city", "country"):
            text = getattr(self, label)
            if text and not _words(text):
                raise ValueError(f"{label} needs a letter or a digit")
        return self


def _has_text(value: str | None) -> str | None:
    """A filter of signs alone would fit every row."""
    if value is not None and not re.search(r"[0-9A-Za-z]", value):
        raise ValueError("needs a letter or a digit")
    return value


class SiteSearch(_Scope):
    last_result: Result | None = Field(
        default=None,
        description=(
            "Result of the newest inspection. official_action is the worst: the FDA recommends "
            "or takes action. Looks at the newest inspection of all, not only in the asked dates."
        ),
    )
    skip_importer_checks: bool = _IMPORTERS


class InspectionSearch(_Scope):
    result: Result | None = Field(
        default=None,
        description=(
            "Most serious result of the inspection. official_action is the worst. "
            "voluntary_action means objectionable conditions that the firm may correct by itself."
        ),
    )
    skip_importer_checks: bool = _IMPORTERS


class CitationSearch(_Scope):
    inspection_id: str | None = Field(
        default=None, pattern=r"^\d{1,12}$", description="From inspections.search."
    )
    rule: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Part of the rule number, such as 21 CFR 117 or 820.30.",
    )
    words: str | None = Field(
        default=None,
        min_length=3,
        max_length=100,
        description="Words in the text of the citation, such as sanitation or allergen.",
    )

    _text = field_validator("rule", "words")(_has_text)


# Search expressions of the engine


def _words(text: str) -> list[str]:
    bare = re.sub(r"[.'\u2019\"(),]", "", text)
    words = re.findall(r"[^\W_]+", bare)
    # C&S, C & S and C and S are one firm.
    return [word for word in words if word.lower() != "and"] or words


def _starts(field: str, text: str) -> str:
    """Every word starts a word of the field. Only letters and digits reach the engine."""
    quotes = "'.,()\"'&Chr(39)&Chr(8217)"
    value = f"' '&Replace(Replace(Replace(PurgeChar([{field}],{quotes}),'-',' '),'/',' '),'&',' ')"
    return " and ".join(f"WildMatch({value},'* {word}*')" for word in _words(text))


def _named(field: str, name: str) -> str:
    """Every word of a firm name in one of its spellings. Marks become single spaces."""
    quotes = "'.,()\"'&Chr(39)&Chr(8217)"
    value = f"PurgeChar([{field}],{quotes})"
    for mark in ("-", "/", "&", "  ", "  "):
        value = f"Replace({value},'{mark}',' ')"
    value = f"' '&{value}&' '"
    words = [",".join(f"'* {form}*'" for form in forms) for forms in WantedName(name).starts()]
    return " and ".join(f"WildMatch({value},{patterns})" for patterns in words)


def _is(field: str, text: str) -> str:
    """The same words and nothing else."""
    quotes = "'.,()\"'&Chr(39)&Chr(8217)"
    value = f"Upper(Trim(Replace(PurgeChar([{field}],{quotes}),'-',' ')))"
    return f"{value}='{' '.join(_words(text)).upper()}'"


def _selections(options: _Scope) -> dict[str, str]:
    """One search for each field. Two on the same field would replace each other."""
    chosen: dict[str, str] = {}
    if options.firm:
        chosen["Legal Name"] = "=" + _named("Legal Name", options.firm)
    if options.fei:
        chosen["FEI Number"] = f"=[FEI Number]='{options.fei.lstrip('0')}'"
    if options.state:
        chosen["Inspection State Code"] = f"=[Inspection State Code]='{options.state.upper()}'"
    if options.city:
        chosen["City Name"] = "=" + _is("City Name", options.city)
    if options.country:
        chosen["Country Name"] = "=" + _starts("Country Name", options.country)
    if options.product:
        chosen["Product Type"] = f"=[Product Type]='{_PRODUCTS[options.product]}'"
    if options.ended_from or options.ended_to:
        low = options.ended_from or date(2000, 1, 1)
        high = options.ended_to or datetime.now(UTC).date() + timedelta(days=366)
        chosen["Inspection End Date"] = (
            f"=[Inspection End Date]>=MakeDate({low.year},{low.month},{low.day}) and "
            f"[Inspection End Date]<=MakeDate({high.year},{high.month},{high.day})"
        )
    visits: list[str] = []
    if isinstance(options, (SiteSearch, InspectionSearch)) and options.skip_importer_checks:
        visits.append("Count({1<[Additional Details]={'FSVP'}>} [Inspection ID])=0")
    if isinstance(options, InspectionSearch) and options.result:
        code = _CODES[options.result]
        visits.append(f"Max({{1}} {_SEVERITY})=Match('{code}','NAI','VAI','OAI')")
    if isinstance(options, CitationSearch):
        if options.inspection_id:
            visits.append(f"[Inspection ID]='{options.inspection_id}'")
        if options.rule:
            rule = re.sub(r"[^0-9A-Za-z .()]", "", options.rule)
            chosen["Act/CFR Number"] = f"=WildMatch([Act/CFR Number],'*{rule}*')"
        if options.words:
            chosen["Long Description"] = "=" + _starts("Long Description", options.words)
    if visits:
        chosen["Inspection ID"] = "=" + " and ".join(visits)
    if isinstance(options, SiteSearch) and options.last_result:
        code = _CODES[options.last_result]
        chosen["FEI Number"] = (
            chosen.get("FEI Number", "=1=1") + f" and {_last_result('{1}')}='{code}'"
        )
    return chosen


def _last_result(scope: str = "") -> str:
    """The most serious result on the newest day. The weight has no ties between results."""
    return (
        f"FirstSortedValue({scope} DISTINCT [Classification Code],"
        f"-([Inspection End Date]*10+{_SEVERITY}))"
    )


_DAY = "Date(Max([Inspection End Date]),'YYYY-MM-DD')"
_PLACE = {
    "street": "MaxString([Street Address Line 1])",
    "city": "MaxString([City Name])",
    "state": "MaxString([Inspection State Code])",
    "zip": "MaxString(Zip)",
    "country": "MaxString([Country Name])",
}
_PRODUCT_LIST = "Concat(DISTINCT [Product Type],'|')"
_SITE_COLUMNS = {
    "fei": "FEI Number",
    "firm": "FirstSortedValue(DISTINCT [Legal Name],-[Inspection End Date])",
    "other_name": "MaxString([Legal Name])",
    **_PLACE,
    "products": _PRODUCT_LIST,
    "inspections": "Count(DISTINCT [Inspection ID])",
    "last_inspection": _DAY,
    "last_result": _last_result(),
    "official_action_inspections": (
        "Count({<[Classification Code]={'OAI'}>} DISTINCT [Inspection ID])"
    ),
    "inspections_with_citations": "Count({<[Posted Citations]={'Yes'}>} DISTINCT [Inspection ID])",
}
_INSPECTION_COLUMNS = {
    "inspection_id": "Inspection ID",
    "fei": "MaxString([FEI Number])",
    "firm": "MaxString([Legal Name])",
    **_PLACE,
    "ended": _DAY,
    "worst": f"Max({_SEVERITY})",
    "areas": "Concat(DISTINCT [Project Area]&'~'&[Classification Code],'|')",
    "products": _PRODUCT_LIST,
    "details": "Concat(DISTINCT [Additional Details],'|')",
    "citations_posted": "MaxString([Posted Citations])",
}
_CITATION_COLUMNS = {
    "inspection_id": "Inspection ID",
    "rule": "Act/CFR Number",
    "short": "Short Description",
    "text": "Long Description",
    "program": "Program Area",
    "fei": "MaxString([FEI Number])",
    "firm": "MaxString([Legal Name])",
    "city": _PLACE["city"],
    "state": _PLACE["state"],
    "country": _PLACE["country"],
    "ended": _DAY,
}


class _Engine:
    """The few calls of the Qlik Engine API that a table needs."""

    def __init__(self, socket: Any) -> None:
        self._socket = socket
        self._sent = 0

    async def call(self, handle: int, method: str, params: Sequence[object]) -> Json:
        self._sent += 1
        await self._socket.send(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": self._sent,
                    "handle": handle,
                    "method": method,
                    "params": params,
                }
            )
        )
        for _ in range(_REPLIES_PER_CALL):
            raw = await asyncio.wait_for(self._socket.recv(), _TIMEOUT_SECONDS)
            try:
                reply = as_object(json.loads(raw))
            except ValueError as exc:
                raise UpstreamError("The FDA dashboard sent an unreadable reply") from exc
            if reply.get("id") == self._sent:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise UpstreamError(f"The FDA dashboard could not run {method}")
                return as_object(reply["result"])
            params_ = reply.get("params")
            if isinstance(params_, dict) and params_.get("mustAuthenticate"):
                raise UpstreamError("The FDA dashboard gave no visitor session")
        raise UpstreamError(f"The FDA dashboard did not answer {method}")

    async def handle(self, method: str, params: Sequence[object], parent: int = 1) -> int:
        found = as_object((await self.call(parent, method, params)).get("qReturn")).get("qHandle")
        if not isinstance(found, int):
            raise UpstreamError(f"The FDA dashboard has changed: {method} found nothing")
        return found

    async def layout(self, handle: int) -> Json:
        return as_object((await self.call(handle, "GetLayout", [])).get("qLayout"))

    async def select(self, chosen: dict[str, str]) -> bool:
        """Narrow the table. False when no row fits, which the engine itself would hide."""
        for field, search in chosen.items():
            await self.call(await self.handle("GetField", [field]), "Select", [search])
        if not chosen:
            return True
        shown = await self.handle(
            "CreateSessionObject",
            [{"qInfo": {"qType": "CurrentSelections"}, "qSelectionObjectDef": {}}],
        )
        current = as_object((await self.layout(shown)).get("qSelectionObject"))
        held = {
            row.get("qField")
            for row in map(as_object, as_list(current.get("qSelections") or []))
            if cast(int, row.get("qSelectedCount") or 0) > 0
        }
        return chosen.keys() <= held

    async def table(
        self, columns: dict[str, str], dimensions: int, sort: Sequence[str], limit: int, offset: int
    ) -> tuple[list[dict[str, str | None]], int]:
        names = list(columns)
        fields = [columns[name] for name in names]
        order = [names.index(name) for name in sort]
        order += [n for n in range(len(names)) if n not in order]
        newest = {"qSortByNumeric": -1}
        shown = await self.handle(
            "CreateSessionObject",
            [
                {
                    "qInfo": {"qType": "table"},
                    "qHyperCubeDef": {
                        "qDimensions": [
                            {
                                "qDef": {
                                    "qFieldDefs": [f"[{field}]"],
                                    "qSortCriterias": [{"qSortByNumeric": 1, "qSortByAscii": 1}],
                                },
                                "qNullSuppression": n == 0 or names[n] == "short",
                            }
                            for n, field in enumerate(fields[:dimensions])
                        ],
                        "qMeasures": [
                            {"qDef": {"qDef": field}, "qSortBy": newest}
                            for field in fields[dimensions:]
                        ],
                        "qInterColumnSortOrder": order,
                        "qMode": "S",
                        "qInitialDataFetch": [
                            {"qTop": offset, "qLeft": 0, "qWidth": len(names), "qHeight": limit}
                        ],
                    },
                }
            ],
        )
        cube = as_object((await self.layout(shown)).get("qHyperCube"))
        size = as_object(cube.get("qSize"))
        total = size.get("qcy")
        faults = [
            info
            for key in ("qDimensionInfo", "qMeasureInfo")
            for info in map(as_object, as_list(cube.get(key)))
            if info.get("qError")
        ]
        if cube.get("qError") or faults or size.get("qcx") != len(names):
            raise UpstreamError("The FDA dashboard has changed: a column is missing")
        if not isinstance(total, int):
            raise UpstreamError("The FDA dashboard sent no row count")
        rows: list[dict[str, str | None]] = []
        for page in map(as_object, as_list(cube.get("qDataPages"))):
            for line in map(as_list, as_list(page.get("qMatrix"))):
                cells = [as_object(cell) for cell in line]
                if len(cells) != len(names):
                    raise UpstreamError("The FDA dashboard sent a short row")
                rows.append({name: _cell(cell) for name, cell in zip(names, cells, strict=True)})
        if len(rows) != min(limit, max(0, total - offset)):
            raise UpstreamError("The FDA dashboard sent fewer rows than it counted")
        return rows, total


def _cell(cell: Json) -> str | None:
    if cell.get("qIsNull"):
        return None
    text = str(cell.get("qText") or "").strip()
    return None if text in ("", "-") else text


class FdaInspectionsAdapter(SourceAdapter):
    provider_id = "fda-inspections"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FDA inspections",
            description=(
                "Food, drug, device, biologics, animal feed and tobacco sites that the FDA "
                "inspected since fiscal year 2009, in the US and abroad, with the date, the "
                "result and the rules that inspectors cited."
            ),
            homepage=_PAGE,
            license="US government work",
            attribution="US Food and Drug Administration (FDA)",
            capabilities=(
                CapabilityDescriptor(
                    id="sites.search",
                    summary=(
                        "Which food, drug or device plants of a company or in a state has the FDA "
                        "inspected, when was the last inspection and how did it end?"
                    ),
                    input_model=SiteSearch,
                ),
                CapabilityDescriptor(
                    id="inspections.search",
                    summary=(
                        "List FDA inspections by firm, place, product and date with the result, "
                        "such as official action indicated."
                    ),
                    input_model=InspectionSearch,
                ),
                CapabilityDescriptor(
                    id="citations.search",
                    summary=(
                        "Which rules did FDA inspectors cite at a firm, or which firms were cited "
                        "for a rule or a problem such as allergens?"
                    ),
                    input_model=CitationSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, SiteSearch):
            return await self._sites(options)
        if isinstance(options, InspectionSearch):
            return await self._inspections(options)
        if isinstance(options, CitationSearch):
            return await self._citations(options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    @asynccontextmanager
    async def _engine(self) -> AsyncIterator[tuple[_Engine, str | None]]:
        apps = await self._http.get(_APPS, allowed_hosts=(HOST,))
        ensure_success(apps, provider=self.provider_id)
        app = re.search(r"^prod\.id=([0-9a-f-]{36})\s*$", apps.text, re.MULTILINE)
        if not app:
            raise UpstreamError("The FDA dashboard has changed: it names no inspections table")
        # The first file of the dashboard opens the anonymous session that each visitor gets. A
        # proxy in front of it sometimes hands out a stored copy, which opens no session.
        visitor = await self._http.get(
            _SESSION, params={"fresh": uuid.uuid4().hex}, allowed_hosts=(HOST,)
        )
        ensure_success(visitor, provider=self.provider_id)
        address = f"wss://{HOST}/hdr/app/{app[1]}/identity/{uuid.uuid4()}"
        try:
            async with self._http.open_socket(
                address, allowed_hosts=(HOST,), timeout_seconds=_TIMEOUT_SECONDS
            ) as socket:
                engine = _Engine(socket)
                if await engine.handle("OpenDoc", [app[1]], parent=-1) != 1:
                    raise UpstreamError("The FDA dashboard did not open its inspections table")
                layout = as_object((await engine.call(1, "GetAppLayout", [])).get("qLayout"))
                loaded = layout.get("qLastReloadTime")
                yield engine, loaded[:10] if isinstance(loaded, str) else None
        except (TimeoutError, WebSocketException) as exc:
            raise UpstreamError("The FDA dashboard stopped answering") from exc

    async def _rows(
        self, options: _Scope, columns: dict[str, str], dimensions: int, day: str
    ) -> tuple[list[dict[str, str | None]], int, str | None]:
        async with self._engine() as (engine, loaded):
            if not await engine.select(_selections(options)):
                return [], 0, loaded
            rows, total = await engine.table(
                columns, dimensions, [day], options.limit, options.offset
            )
        for row in rows:
            if (options.state and row["state"] != options.state.upper()) or (
                options.fei and row["fei"] != options.fei.lstrip("0")
            ):
                raise UpstreamError("The FDA dashboard did not apply the filters")
        return rows, total, loaded

    async def _sites(self, options: SiteSearch) -> AdapterResult:
        rows, total, loaded = await self._rows(options, _SITE_COLUMNS, 1, "last_inspection")
        sites: list[Json] = []
        items: list[Primitive] = []
        for row in rows:
            fei, name = row["fei"], row["firm"] or row["other_name"]
            if not fei or not name:
                raise UpstreamError("An FDA site has no number or name")
            site: Json = {
                "fei": fei,
                "firm": name,
                **{key: row[key] for key in _PLACE},
                "products": _listed(row["products"]),
                "inspections": _count(row["inspections"]),
                "last_inspection": row["last_inspection"],
                "last_result": _RESULTS.get(row["last_result"] or ""),
                "official_action_inspections": _count(row["official_action_inspections"]),
                "inspections_with_citations": _count(row["inspections_with_citations"]),
                "record_url": _FIRM + fei,
            }
            sites.append(site)
            items.append(
                Organization(
                    id=f"{self.provider_id}:{fei}",
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    summary=f"Last FDA inspection ended {row['last_inspection']}: "
                    f"{str(site['last_result'] or 'no result').replace('_', ' ')}",
                    url=_FIRM + fei,
                    location=_where(row),
                    identifiers={"fei": fei},
                    attributes=site,
                )
            )
        note = (
            "One row is one site, by its FDA number. Counts and dates cover the asked filters. "
            "A firm name is a candidate, so check the address."
        )
        return self._answer("sites", sites, items, options, total, loaded, note)

    async def _inspections(self, options: InspectionSearch) -> AdapterResult:
        rows, total, loaded = await self._rows(options, _INSPECTION_COLUMNS, 1, "ended")
        found: list[Json] = []
        items: list[Primitive] = []
        for row in rows:
            number, name, fei = row["inspection_id"], row["firm"], row["fei"]
            if not number or not name or not fei:
                raise UpstreamError("An FDA inspection has no number or firm")
            worst = _count(row["worst"])
            result = list(_RESULTS.values())[worst - 1] if worst in (1, 2, 3) else None
            areas: list[JsonValue] = []
            for part in _listed(row["areas"]):
                area, _, code = str(part).partition("~")
                areas.append({"area": area or None, "result": _RESULTS.get(code)})
            line: Json = {
                "inspection_id": number,
                "fei": fei,
                "firm": name,
                **{key: row[key] for key in _PLACE},
                "ended": row["ended"],
                "result": result,
                "areas": areas,
                "products": _listed(row["products"]),
                "details": _listed(row["details"]),
                "citations_posted": row["citations_posted"] == "Yes",
                "record_url": _FIRM + fei,
            }
            found.append(line)
            items.append(
                Event(
                    id=f"{self.provider_id}:inspection-{number}",
                    provider=self.provider_id,
                    title=f"FDA inspection of {name}",
                    name=f"FDA inspection of {name}",
                    summary=(result or "no result").replace("_", " "),
                    url=_FIRM + fei,
                    end_at=_moment(row["ended"]),
                    location=_where(row),
                    organizer="US Food and Drug Administration",
                    identifiers={"inspection_id": number, "fei": fei},
                    attributes=line,
                )
            )
        note = (
            "result is the most serious one over the areas of the inspection that match the "
            "filters. With citations_posted, pass inspection_id to citations.search."
        )
        return self._answer("inspections", found, items, options, total, loaded, note)

    async def _citations(self, options: CitationSearch) -> AdapterResult:
        rows, total, loaded = await self._rows(options, _CITATION_COLUMNS, 5, "ended")
        found: list[Json] = []
        items: list[Primitive] = []
        for n, row in enumerate(rows, options.offset):
            number, name, fei, text = row["inspection_id"], row["firm"], row["fei"], row["text"]
            if not number or not name or not fei:
                raise UpstreamError("An FDA citation has no inspection or firm")
            line: Json = {
                "inspection_id": number,
                "ended": row["ended"],
                "fei": fei,
                "firm": name,
                "city": row["city"],
                "state": row["state"],
                "country": row["country"],
                "program": row["program"],
                "rule": row["rule"],
                "problem": row["short"],
                "text": text,
                "record_url": _FIRM + fei,
            }
            found.append(line)
            items.append(
                Event(
                    id=f"{self.provider_id}:citation-{number}-{n}",
                    provider=self.provider_id,
                    title=f"{row['short'] or row['rule'] or 'Citation'}: {name}",
                    name=f"FDA citation of {name}",
                    summary=text,
                    url=_FIRM + fei,
                    end_at=_moment(row["ended"]),
                    location=_where(row),
                    organizer="US Food and Drug Administration",
                    identifiers={"inspection_id": number, "fei": fei},
                    attributes=line,
                )
            )
        note = (
            "One row is one cited rule of one inspection. Inspectors list what they saw on form "
            "483. It is not a final finding that the firm broke the law."
        )
        return self._answer("citations", found, items, options, total, loaded, note)

    def _answer(
        self,
        label: str,
        rows: list[Json],
        items: list[Primitive],
        options: _Scope,
        total: int,
        loaded: str | None,
        note: str,
    ) -> AdapterResult:
        end = options.offset + len(rows)
        if options.firm:
            wanted = WantedName(options.firm)
            for row in rows:
                row["name_match"] = wanted.label(str(row["firm"]))
            note += f" {CANDIDATE_NOTE}"
        return AdapterResult(
            data={
                label: cast(JsonValue, rows),
                "count": len(rows),
                "total": total,
                "data_date": loaded,
                "note": note + " The FDA adds an inspection each week once its result is final, "
                "often months after the visit, and leaves out inspections that states did for it. "
                "The USDA inspects meat, poultry and egg products, so those plants may be missing. "
                "No row is not proof that a site was never inspected.",
            },
            source_urls=[_PAGE],
            primitives=items,
            page=Page(total=total, next_cursor=str(end) if end < total else None),
        )


def _listed(text: str | None) -> list[JsonValue]:
    return [part for part in (text or "").split("|") if part and part != "-"]


def _count(text: str | None) -> int:
    return int(text) if text and text.isdigit() else 0


def _where(row: dict[str, str | None]) -> str | None:
    parts = [row.get(key) for key in ("city", "state", "country")]
    return ", ".join(part for part in parts if part) or None


def _moment(day: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(day or "").replace(tzinfo=UTC)
    except ValueError:
        return None


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [FdaInspectionsAdapter(http)]
