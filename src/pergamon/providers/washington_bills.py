"""Washington State Legislature bill versions and action history, read from its public web service.

The Legislature publishes a keyless SOAP/HTTP-GET service. Each bill number in a biennium has
one record per published version (original, substitute, engrossed, and so on). A listed bill is
a proposal. The adapter reports the publisher's own status text and action dates and never
decides whether a bill became law.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlencode
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Document, Event, Primitive
from pergamon.providers.base import SourceAdapter

_HOST = "wslwebservices.leg.wa.gov"
_SERVICE = f"https://{_HOST}/LegislationService.asmx"
_NAMESPACE = "http://WSLWebServices.leg.wa.gov/"
_HOMEPAGE = "https://app.leg.wa.gov/billsummary"
_TERMS = "https://leg.wa.gov/pages/disclaimer.aspx"
_NO_DATE = "0001-01-01T00:00:00"

_BIENNIUM = r"^[0-9]{4}-[0-9]{2}$"
_BILL_ID = r"^[0-9A-Z]{2,8} [0-9]{1,4}$"

_VERSION_SCOPE = (
    "Each record is one published version of a bill as the Washington State Legislature's web "
    "service lists it. A listed bill or version is a proposal. This operation does not decide "
    "whether a bill became law: read the status text, the history line and the action date as "
    "the Legislature publishes them, and confirm law in the session laws and the RCW."
)
_VERSION_LIMITS = (
    "Status, history line and action date describe one version as of this request. 'active' is "
    "the publisher's flag and more than one version can be active. Versions that share a bill "
    "id are merged into one record; when their statuses disagree, no status is reported for "
    "that record and the disagreement is listed. Sponsors and other people are not included."
)
_ACTION_SCOPE = (
    "Action lines are the Legislature's published legislative history for this bill number in "
    "this biennium, in published order. A line is a recorded step, not an outcome. The feed is "
    "grouped by bill version and repeats earlier actions under later versions, so counting rows "
    "overstates the number of actions. The version id on a row is the label the row is "
    "published under and does not by itself show which version the action concerned."
)


def _check_biennium(value: str) -> str:
    """Washington biennia start in an odd year: 2025-26 covers the 2025 and 2026 sessions."""
    start, end = int(value[:4]), int(value[5:])
    if start % 2 != 1 or not 1991 <= start <= 2099 or end != (start + 1) % 100:
        raise ValueError("biennium must be an odd start year and the next year, like 2025-26")
    return value


class _BienniumOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    biennium: str = Field(
        pattern=_BIENNIUM,
        description="Two-year legislative session, for example 2025-26 (first available 1991-92)",
    )
    bill_number: int = Field(
        ge=1, le=9999, description="Bill number without a prefix, for example 1217 for HB 1217"
    )

    @field_validator("biennium")
    @classmethod
    def _valid_biennium(cls, value: str) -> str:
        return _check_biennium(value)


class BillGet(_BienniumOptions):
    pass


class BillHistory(_BienniumOptions):
    bill_id: str | None = Field(
        default=None,
        pattern=_BILL_ID,
        description="Keep only action lines published under this version id, for example "
        "EHB 1217 (see the versions returned by bills.get)",
    )
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


Flag = Literal["true", "false"]
_Date = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T00:00:00$")]


class _Status(BaseModel, strict=True, populate_by_name=True, str_strip_whitespace=True):
    history_line: str | None = Field(default=None, alias="HistoryLine")
    action_date: _Date = Field(alias="ActionDate")
    amended_by_opposite_body: Flag = Field(alias="AmendedByOppositeBody")
    partial_veto: Flag = Field(alias="PartialVeto")
    veto: Flag = Field(alias="Veto")
    amendments_exist: Flag = Field(alias="AmendmentsExist")
    status: str | None = Field(default=None, alias="Status")


class _Companion(BaseModel, strict=True, populate_by_name=True, str_strip_whitespace=True):
    biennium: str = Field(alias="Biennium", pattern=_BIENNIUM)
    bill_id: str = Field(alias="BillId", pattern=_BILL_ID)
    status: str | None = Field(default=None, alias="Status")


class _Version(BaseModel, strict=True, populate_by_name=True, str_strip_whitespace=True):
    biennium: str = Field(alias="Biennium", pattern=_BIENNIUM)
    bill_id: str = Field(alias="BillId", pattern=_BILL_ID)
    bill_number: str = Field(alias="BillNumber", pattern=r"^[0-9]{1,4}$")
    substitute_version: str = Field(alias="SubstituteVersion", pattern=r"^[0-9]{1,2}$")
    engrossed_version: str = Field(alias="EngrossedVersion", pattern=r"^[0-9]{1,2}$")
    type_code: str = Field(alias="ShortLegislationType", min_length=1)
    type_name: str = Field(alias="LongLegislationType", min_length=1)
    original_agency: str = Field(alias="OriginalAgency", min_length=1)
    active: Flag = Field(alias="Active")
    state_fiscal_note: Flag = Field(alias="StateFiscalNote")
    local_fiscal_note: Flag = Field(alias="LocalFiscalNote")
    appropriations: Flag = Field(alias="Appropriations")
    short_description: str = Field(alias="ShortDescription")
    request: str | None = Field(default=None, alias="Request")
    introduced_date: _Date = Field(alias="IntroducedDate")
    long_description: str = Field(alias="LongDescription")
    legal_title: str = Field(alias="LegalTitle")
    current_status: _Status = Field(alias="CurrentStatus")
    companions: list[_Companion] = Field(default_factory=list)


class _Action(BaseModel, strict=True, populate_by_name=True, str_strip_whitespace=True):
    bill_id: str = Field(alias="BillId", pattern=_BILL_ID)
    history_line: str = Field(alias="HistoryLine", min_length=1)
    action_date: _Date = Field(alias="ActionDate")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _leaves(element: Element) -> dict[str, str]:
    """Text of the leaf children, keyed by local name. An empty element reads as an empty string."""
    return {
        _local(str(child.tag)): (child.text or "").strip() for child in element if len(child) == 0
    }


def _day(value: str) -> str | None:
    """The publisher writes 0001-01-01 when a version has no action date."""
    if value == _NO_DATE:
        return None
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError as exc:
        raise UpstreamError(f"Washington legislature returned an invalid date: {value}") from exc


def _text(value: str | None) -> str | None:
    return value or None


def _bill_page(biennium: str, bill_number: int) -> str:
    query = urlencode({"BillNumber": bill_number, "Year": int(biennium[:4]), "Initiative": "false"})
    return f"{_HOMEPAGE}?{query}"


def _slug(bill_id: str) -> str:
    return bill_id.replace(" ", "-")


class WashingtonBillsAdapter(SourceAdapter):
    provider_id = "wa-bills"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"bills.get", "bills.history"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Washington State Legislature bills",
            description=(
                "Status, versions and legislative history of Washington State bills from the "
                "Legislature's public web service. Choose a biennium and a bill number. The "
                "status is the publisher's own text for a proposal and is not a statement that "
                "a bill is law."
            ),
            homepage=_HOMEPAGE,
            license=(
                "Washington State Legislature public information; see "
                f"{_TERMS} for the publisher's terms and disclaimer"
            ),
            attribution="Washington State Legislature, Legislative Information (leg.wa.gov)",
            capabilities=(
                CapabilityDescriptor(
                    id="bills.get",
                    summary=(
                        "Get every published version of a Washington bill for a biennium: "
                        "status text, last action date, description, fiscal-note flags, "
                        "companion bills and the official bill page."
                    ),
                    input_model=BillGet,
                ),
                CapabilityDescriptor(
                    id="bills.history",
                    summary=(
                        "List the dated legislative history lines of one Washington bill "
                        "number in a biennium, in published order, optionally for one version."
                    ),
                    input_model=BillHistory,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if capability_id == "bills.get" and isinstance(options, BillGet):
                return await self._get(options)
            if capability_id == "bills.history" and isinstance(options, BillHistory):
                return await self._history(options)
        except ValidationError as exc:
            raise UpstreamError("Invalid Washington legislature response") from exc
        raise UpstreamError(f"Unsupported Washington bills request: {capability_id}")

    async def _fetch(self, operation: str, params: dict[str, str | int]) -> tuple[Element, str]:
        result = await self._http.get(
            f"{_SERVICE}/{operation}", allowed_hosts=(_HOST,), params=params
        )
        ensure_success(result, provider=self.provider_id)
        try:
            root = SafeElementTree.fromstring(result.content)
        except (ParseError, ValueError, DefusedXmlException) as exc:
            raise UpstreamError(f"Washington legislature {operation} returned invalid XML") from exc
        if root.tag != f"{{{_NAMESPACE}}}{_expected_root(operation)}":
            raise UpstreamError(f"Washington legislature {operation} returned an unexpected root")
        return root, result.source_url()

    async def _get(self, options: BillGet) -> AdapterResult:
        root, source = await self._fetch(
            "GetLegislation",
            {"biennium": options.biennium, "billNumber": options.bill_number},
        )
        versions = [self._parse_version(item) for item in root]
        if not versions:
            raise ResourceNotFound(
                f"No Washington legislation numbered {options.bill_number} in {options.biennium}"
            )
        for version in versions:
            if version.biennium != options.biennium or int(version.bill_number) != (
                options.bill_number
            ):
                raise UpstreamError("Washington legislature returned a different bill than asked")
            if int(version.bill_id.rsplit(" ", 1)[1]) != options.bill_number:
                raise UpstreamError(f"Bill id {version.bill_id} does not match its bill number")
        records = [self._record(options, group) for group in _group(versions)]
        page = _bill_page(options.biennium, options.bill_number)
        return AdapterResult(
            data={
                "biennium": options.biennium,
                "session_years": [int(options.biennium[:4]), int(options.biennium[:4]) + 1],
                "bill_number": options.bill_number,
                "versions": records,
                "version_count": len(records),
                "active_version_ids": [r["bill_id"] for r in records if r["active"] is True],
                "official_page": page,
                "scope": _VERSION_SCOPE,
                "limitations": _VERSION_LIMITS,
            },
            source_urls=[source],
            page=Page(next_cursor=None, total=len(records)),
            primitives=[self._document(record) for record in records],
        )

    async def _history(self, options: BillHistory) -> AdapterResult:
        begin = f"{options.biennium[:4]}-01-01"
        finish = f"{int(options.biennium[:4]) + 1}-12-31"
        root, source = await self._fetch(
            "GetLegislativeStatusChangesByBillNumber",
            {
                "biennium": options.biennium,
                "billNumber": options.bill_number,
                "beginDate": begin,
                "endDate": finish,
            },
        )
        actions = [_Action.model_validate(_leaves(item)) for item in root]
        if not actions:
            raise ResourceNotFound(
                f"No Washington legislative history for bill number {options.bill_number} "
                f"in {options.biennium}"
            )
        for action in actions:
            if int(action.bill_id.rsplit(" ", 1)[1]) != options.bill_number:
                raise UpstreamError(f"Bill id {action.bill_id} does not match its bill number")
            day = _day(action.action_date)
            if day is not None and not begin <= day <= finish:
                raise UpstreamError(f"Action date {day} is outside the {options.biennium} window")
        numbered = list(enumerate(actions, start=1))
        if options.bill_id is not None:
            numbered = [(n, a) for n, a in numbered if a.bill_id == options.bill_id]
        total = len(numbered)
        window = numbered[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        versions: list[str] = []
        for action in actions:
            if action.bill_id not in versions:
                versions.append(action.bill_id)
        page = _bill_page(options.biennium, options.bill_number)
        events: list[Primitive] = [
            Event(
                id=primitive_id(
                    self.provider_id, options.biennium, options.bill_number, "action", number
                ),
                provider=self.provider_id,
                title=action.history_line,
                name=action.history_line,
                url=page,
                identifiers={
                    "bill_id": action.bill_id,
                    "bill_number": str(options.bill_number),
                    "biennium": options.biennium,
                },
                attributes={"sequence": number, "action_date": _day(action.action_date)},
            )
            for number, action in window
        ]
        return AdapterResult(
            primitives=events,
            data={
                "biennium": options.biennium,
                "bill_number": options.bill_number,
                "bill_id_filter": options.bill_id,
                "date_window": [begin, finish],
                "versions_in_feed": versions,
                "actions": [
                    {
                        "id": event.id,
                        "sequence": event.attributes["sequence"],
                        "bill_id": event.identifiers["bill_id"],
                        "action_date": event.attributes["action_date"],
                        "history_line": event.title,
                    }
                    for event in events
                ],
                "count": len(window),
                "total": total,
                "offset": options.offset,
                "official_page": page,
                "scope": _ACTION_SCOPE,
            },
            source_urls=[source],
            page=Page(next_cursor=str(end) if end < total else None, total=total),
        )

    @staticmethod
    def _parse_version(item: Element) -> _Version:
        values: dict[str, object] = dict(_leaves(item))
        for child in item:
            name = _local(str(child.tag))
            if name == "ShortLegislationType":
                values |= _leaves(child)
            elif name == "CurrentStatus":
                values["CurrentStatus"] = _leaves(child)
            elif name == "Companions":
                values["companions"] = [_leaves(companion) for companion in child]
        return _Version.model_validate(values)

    def _record(self, options: BillGet, group: list[_Version]) -> dict[str, JsonValue]:
        first = group[0]
        statuses = {
            (v.current_status.status, v.current_status.history_line, v.current_status.action_date)
            for v in group
        }
        conflict = len(statuses) > 1
        current = first.current_status
        record: dict[str, JsonValue] = {
            "id": primitive_id(self.provider_id, first.biennium, _slug(first.bill_id)),
            "biennium": first.biennium,
            "bill_id": first.bill_id,
            "bill_number": int(first.bill_number),
            "substitute_version": int(first.substitute_version),
            "engrossed_version": int(first.engrossed_version),
            "bill_type": first.type_code,
            "bill_type_name": first.type_name,
            "original_agency": first.original_agency,
            "active": first.active == "true",
            "short_description": _text(first.short_description),
            "description": _text(first.long_description),
            "legal_title": _text(first.legal_title),
            "introduced_date": _day(first.introduced_date),
            "status": None if conflict else _text(current.status),
            "status_history_line": None if conflict else _text(current.history_line),
            "status_action_date": None if conflict else _day(current.action_date),
            "amended_by_opposite_body": current.amended_by_opposite_body == "true",
            "partial_veto": current.partial_veto == "true",
            "veto": current.veto == "true",
            "amendments_exist": current.amendments_exist == "true",
            "state_fiscal_note": first.state_fiscal_note == "true",
            "local_fiscal_note": first.local_fiscal_note == "true",
            "appropriations": first.appropriations == "true",
            "companions": [
                {"biennium": c.biennium, "bill_id": c.bill_id, "status": _text(c.status)}
                for c in first.companions
            ],
            "duplicate_rows": len(group),
            "status_conflict": (
                [
                    {"status": s, "history_line": h, "action_date": _day(a)}
                    for s, h, a in sorted(statuses, key=repr)
                ]
                if conflict
                else None
            ),
            "url": _bill_page(options.biennium, options.bill_number),
        }
        return record

    def _document(self, record: dict[str, JsonValue]) -> Primitive:
        def text(key: str) -> str | None:
            value = record.get(key)
            return value if isinstance(value, str) else None

        keys = (
            "biennium",
            "bill_number",
            "substitute_version",
            "engrossed_version",
            "bill_type_name",
            "original_agency",
            "active",
            "introduced_date",
            "status",
            "status_history_line",
            "status_action_date",
            "veto",
            "partial_veto",
            "duplicate_rows",
            "status_conflict",
        )
        bill_id = text("bill_id") or "unknown"
        label = text("short_description")
        return Document(
            id=text("id") or primitive_id(self.provider_id, bill_id),
            provider=self.provider_id,
            title=f"{bill_id}: {label}" if label else bill_id,
            summary=text("description"),
            url=text("url"),
            document_type="legislative_bill_version",
            identifiers={
                "bill_id": bill_id,
                "bill_number": str(record["bill_number"]),
                "biennium": str(record["biennium"]),
            },
            attributes={key: record[key] for key in keys if record.get(key) is not None},
        )


def _expected_root(operation: str) -> str:
    return "ArrayOfLegislation" if operation == "GetLegislation" else "ArrayOfLegislativeStatus"


def _group(versions: list[_Version]) -> list[list[_Version]]:
    """Group rows that share a bill id, keeping first-seen order.

    The service can list the same bill id more than once (observed for the unamended original
    of 2025-26 HB 1217). Identity is the bill id, so such rows form one record.
    """
    groups: dict[str, list[_Version]] = {}
    for version in versions:
        groups.setdefault(version.bill_id, []).append(version)
    for group in groups.values():
        reference = group[0].model_dump(exclude={"current_status"})
        if any(v.model_dump(exclude={"current_status"}) != reference for v in group[1:]):
            raise UpstreamError(f"Washington legislature lists {group[0].bill_id} with two shapes")
    return list(groups.values())
