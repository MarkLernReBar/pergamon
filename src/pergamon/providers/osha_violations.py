"""OSHA inspections, violations and fines from the open data of the US Labor Department.

The daily files (``osha_files``) hold every inspection and need no key. They answer for inspections
opened since 2016. The API (``osha_api``) needs a free key. It answers for the years before, and it
adds the last step of a case.

An inspection without a violation row is "not known" here and never "none". The case may be open, or
its rows may lie outside the part of the file that was read.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    PergamonError,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
)
from pergamon.http import HttpGateway, note_unread
from pergamon.primitives import Event, Primitive
from pergamon.providers import osha_api, osha_files
from pergamon.providers.base import SourceAdapter
from pergamon.providers.osha_files import INSPECTIONS_URL, OLDER, RECENT, VIOLATIONS_URL, Json
from pergamon.providers.utils import if_read

PROVIDER = "osha-violations"
_PORTAL = "https://data.dol.gov/datasets"
_BY_HAND = "https://www.osha.gov/ords/imis/establishment.html"
_RECORD = "https://www.osha.gov/ords/imis/establishment.inspection_detail?id="
_NOT_CLEAN = (
    "violations_known false means that no violation row was found, so the result is not known. It "
    "never means a clean record. OSHA has up to six months to cite an employer, and rows can lie "
    "outside the part of the file that was read. A read of the whole file on 26 December 2026 "
    "found violations for only 2 of 190,363 such inspections opened since 2021. Search a company "
    f"by hand at {_BY_HAND}"
)
_FINES = (
    "total_current_penalty is what is due now. total_initial_penalty is what OSHA first asked, "
    "before any appeal or settlement. A company name is a candidate, so check the address."
)
_API_GAPS = (
    "Inspections before 2016 come from the Labor Department's API. In December 2026 its copy "
    "lacked about a quarter of them, so an empty answer proves nothing."
)
NO_KEY = (
    "Inspections before 2016 were not read. They need a free key from "
    "https://data.dol.gov/registration in PERGAMON_DOL_API_KEY."
)
CHUNK_NOTE = (
    "inspection_chunk and violation_chunk are always empty now, because several parts of each file "
    "are read."
)
_ENDINGS = frozenset("INC LLC LLP LP LTD CORP CORPORATION CO INCORPORATED".split())
_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}

Reason = Literal[
    "accident",
    "complaint",
    "referral",
    "monitoring",
    "variance",
    "follow_up",
    "related",
    "planned",
    "program_related",
    "other",
    "death_or_catastrophe",
    "emphasis_program",
]
_REASONS: dict[str, Reason] = {
    "A": "accident",
    "B": "complaint",
    "C": "referral",
    "D": "monitoring",
    "E": "variance",
    "F": "follow_up",
    "G": "related",
    "H": "planned",
    "I": "program_related",
    "J": "other",
    "K": "other",
    "L": "other",
    "M": "death_or_catastrophe",
    "N": "emphasis_program",
}
_SCOPES = {"A": "complete", "B": "partial", "C": "records_only", "D": "no_inspection"}
_OWNERS = {"A": "private", "B": "local_government", "C": "state_government", "D": "federal_agency"}
_KINDS = {
    "S": "serious",
    "O": "other_than_serious",
    "W": "willful",
    "R": "repeat",
    "U": "unclassified",
}
_EVENTS = {
    "Z": "issued",
    "P": "more_time_to_fix_asked",
    "I": "informal_settlement",
    "A": "amended",
    "W": "employer_withdrew_contest",
    "D": "government_dismissed",
    "L": "state_settlement",
    "Y": "state_decision",
    "F": "formal_settlement",
    "J": "judge_decision",
    "R": "review_commission",
    "1": "state_lower_court",
    "2": "appeals_court",
    "3": "supreme_court",
    "C": "contested",
    "B": "fine_reduced_for_fixing",
    "O": "judge_order",
    "Q": "national_office_change",
}
_LABELS = {
    "A": "Accident",
    "B": "Complaint",
    "C": "Referral",
    "D": "Monitoring",
    "E": "Variance",
    "F": "Follow-Up",
    "G": "Unprogrammed Related",
    "H": "Planned",
    "I": "Programmed Related",
    "J": "Unprogrammed Other",
    "K": "Programmed Other",
    "L": "Other",
    "M": "Fatality/Catastrophe",
    "N": "Unprogrammed Emphasis",
}


class InspectionSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    company_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the name of the inspected site, in any order, such as Tyson. Endings such "
            "as Inc and LLC are ignored."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state or territory, as two letters or a name, such as NE or Nebraska.",
    )
    city: str | None = Field(default=None, min_length=2, max_length=60)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="Trade, by industry code or its first digits. 238 is all trade contractors.",
    )
    reason: Reason | None = Field(default=None, description="Why OSHA came.")
    opened_from: date | None = Field(
        default=None,
        description=(
            "Only inspections that started on or after this date. Default is 2021-01-01. An "
            "earlier date takes longer, and dates before 2016 need PERGAMON_DOL_API_KEY."
        ),
    )
    opened_to: date | None = Field(
        default=None, description="Only inspections that started on or before this date."
    )
    min_penalty: float | None = Field(
        default=None, ge=0, le=1_000_000_000, description="Least total of current fines in USD."
    )
    violations_only: bool = Field(
        default=False, description="Keep only inspections with a violation on record."
    )
    sort: Literal["penalty", "newest"] = Field(
        default="penalty", description="Highest fines first, or newest inspection first."
    )
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("state")
    @classmethod
    def _code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        name = " ".join(re.findall(r"[a-z]+", value.casefold()))
        code = US_STATES.get(name) or _TERRITORIES.get(name) or name.replace(" ", "").upper()
        if code not in STATE_CODES and code not in _TERRITORIES.values():
            raise ValueError("Use a US state or territory, such as NE or Nebraska")
        return code

    @model_validator(mode="after")
    def _check(self) -> InspectionSearch:
        if not any((self.company_name, self.state, self.city, self.zip_code, self.naics)):
            raise ValueError("Give a company_name, state, city, zip_code or naics")
        if self.opened_from and self.opened_to and self.opened_from > self.opened_to:
            raise ValueError("opened_from is after opened_to")
        if self.company_name and not _words(self.company_name):
            raise ValueError("company_name needs a letter or a digit")
        return self


class InspectionGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    activity_nr: str = Field(
        pattern=r"^\d{1,12}(?:\.\d{1,3})?$",
        description="OSHA inspection number, from inspections.search.",
    )


def _words(text: str) -> list[str]:
    words = re.findall(r"[^\W_]+(?:['&-][^\W_]+)*", text)
    return [w for w in words if w.upper() not in _ENDINGS] or words


def _text(value: JsonValue | None) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


def _day(value: JsonValue | None) -> str | None:
    text = _text(value)
    return text[:10] if text and re.match(r"\d{4}-\d\d-\d\d", text) else None


def _number(value: JsonValue | None) -> float | None:
    try:
        return float(str(value).replace(",", "")) if value not in (None, "") else None
    except ValueError as exc:
        raise UpstreamError("The Labor Department sent a fine that is not a number") from exc


def rule(standard: str | None) -> str | None:
    """19101030 G02 is 29 CFR 1910.1030. The general duty clause has no rule number."""
    if not standard:
        return None
    if re.match(r"5A0*1", standard.replace(" ", "")):
        return "OSH Act section 5(a)(1), general duty clause"
    found = re.match(r"(19\d\d)(\d{4})(?:\s|$)", standard)
    return f"29 CFR {found[1]}.{int(found[2])}" if found else None


def _violation(row: Json) -> Json:
    standard = _text(row.get("standard"))
    return {
        "citation": _text(row.get("citation_id")),
        "type": _KINDS.get(str(row.get("viol_type") or "")),
        "standard": standard,
        "rule": rule(standard),
        "issued": _day(row.get("issuance_date")),
        "fix_by": _day(row.get("abate_date")),
        "fine_usd": _number(row.get("current_penalty")),
        "first_fine_usd": _number(row.get("initial_penalty")),
        "maybe_withdrawn": False,
        "contested": _day(row.get("contest_date")),
        "final": _day(row.get("final_order_date")),
        "instances": row.get("nr_instances"),
        "people_exposed": row.get("nr_exposed"),
    }


def _from_history(events: list[Json]) -> Json:
    """One violation as its history tells it. The events run from the oldest to the newest.

    A row for a late repair (F) has its own fine. A row without a type is a note by the office. A
    contest (C) is often entered after the settlement and repeats the first fine. The newest other
    row states what counts now, and a blank fine there means that the fine is gone. This gave the
    fine and the type of 99.9% of 1.6 million violations that the files also state.
    """
    steps = [e for e in events if e.get("pen_fta") != "F" and _text(e.get("hist_vtype"))] or events
    steps = [e for e in steps if e.get("hist_event") != "C"] or steps
    issued = next((e for e in steps if e.get("hist_event") == "Z"), None)
    contested = next((e for e in events if e.get("hist_event") == "C"), None)
    now = _number(steps[-1].get("hist_penalty"))
    dropped = now is None and any(_number(e.get("hist_penalty")) for e in steps)
    return {
        "citation": _text(steps[-1].get("citation_id")),
        "type": _KINDS.get(str(steps[-1].get("hist_vtype") or "")),
        "standard": None,
        "rule": None,
        "issued": _day(issued.get("hist_date")) if issued else None,
        "fix_by": _day(steps[-1].get("hist_abate_date")),
        "fine_usd": 0.0 if dropped else now,
        "first_fine_usd": _number(issued.get("hist_penalty")) if issued else None,
        "maybe_withdrawn": dropped,
        "contested": _day(contested.get("hist_date")) if contested else None,
        "final": None,
        "instances": None,
        "people_exposed": None,
    }


def _last_event(events: list[Json]) -> Json:
    last = events[-1]
    code = str(last.get("hist_event") or "")
    return {"last_event": _EVENTS.get(code), "last_event_on": _day(last.get("hist_date"))}


def _violations(rows: list[Json], history: list[Json]) -> list[Json]:
    """The violations of one inspection. A deleted one does not come back through its history."""
    events: dict[str, list[Json]] = defaultdict(list)
    for event in history:
        events[str(event.get("citation_id"))].append(event)
    deleted = {str(row.get("citation_id")) for row in rows if row.get("delete_flag")}
    found = {
        str(row.get("citation_id")): _violation(row) for row in rows if not row.get("delete_flag")
    }
    for citation, steps in events.items():
        if citation not in deleted:
            found.setdefault(citation, _from_history(steps))
            found[citation] |= _last_event(steps)
    return [found[citation] for citation in sorted(found)]


def _total(violations: list[Json] | None, field: str) -> float | None:
    """The sum of the fines. A violation without a fine adds nothing."""
    if violations is None:
        return None
    return round(sum(cast(float, v[field] or 0) for v in violations), 2)


def _inspection(row: Json, violations: list[Json] | None) -> Json:
    number, name = _text(row.get("activity_nr")), _text(row.get("estab_name"))
    if not number or not name:
        raise UpstreamError("An OSHA inspection has no number or name")
    kinds = [str(v["type"]) for v in violations or [] if v["type"]]
    closed, people = _day(row.get("close_case_date")), _text(row.get("nr_in_estab"))
    kind = str(row.get("insp_type") or "")
    return {
        "activity_nr": number,
        "establishment_name": name,
        "street": _text(row.get("site_address")),
        "city": _text(row.get("site_city")),
        "state": _text(row.get("site_state")),
        "zip": _text(row.get("site_zip")),
        "owner": _OWNERS.get(str(row.get("owner_type") or "")),
        "naics_code": None if row.get("naics_code") == "000000" else _text(row.get("naics_code")),
        "employees_at_site": int(people) if people and people.isdecimal() else None,
        "open_date": _day(row.get("open_date")),
        "close_date": closed,
        "case_status": "closed" if closed else "open",
        "inspection_type": _LABELS.get(kind),
        "reason": _REASONS.get(kind),
        "scope": _SCOPES.get(str(row.get("insp_scope") or "")),
        "subject": {"S": "safety", "H": "health"}.get(str(row.get("safety_hlth") or "")),
        "violations_known": violations is not None,
        "violation_count": len(violations) if violations is not None else None,
        "violations_by_type": {kind: kinds.count(kind) for kind in sorted(set(kinds))},
        "total_current_penalty": _total(violations, "fine_usd"),
        "total_initial_penalty": _total(violations, "first_fine_usd"),
        "source_url": f"{_RECORD}{number}.015",
    }


def _event(row: Json) -> Event:
    name = f"OSHA inspection of {row['establishment_name']}"
    opened = row["open_date"]
    return Event(
        id=f"{PROVIDER}:{row['activity_nr']}",
        provider=PROVIDER,
        title=name,
        name=name,
        summary=(
            f"{row['violation_count']} violations, ${row['total_current_penalty']:,.0f} in fines"
            if row["violations_known"]
            else "No violation row was found, so the result is not known"
        ),
        url=str(row["source_url"]),
        start_at=datetime.fromisoformat(str(opened)).replace(tzinfo=UTC) if opened else None,
        location=", ".join(str(row[k]) for k in ("street", "city", "state") if row[k]) or None,
        organizer="Occupational Safety and Health Administration",
        identifiers={"osha_activity_nr": str(row["activity_nr"])},
        labels=[
            "osha_inspection",
            str(row["case_status"]),
            "statutory",
            *(["has_violations"] if row["violation_count"] else []),
        ],
        attributes=row,
    )


def _covers(held: osha_files.Held) -> Json:
    covered = held.covered
    return {
        "opened_from": covered.since,
        "newest_inspection": covered.newest,
        "file_date": covered.file_date,
        "inspections_by_year": cast(JsonValue, covered.by_year),
        "violations_indexed": covered.violations,
    }


def _indexed(held: osha_files.Held | None) -> Json:
    """Fields of an earlier version, for callers that still read them."""
    return {
        "inspection_chunk": None,
        "violation_chunk": None,
        "inspections_indexed": held.covered.inspections if held else None,
        "violations_indexed": held.covered.violations if held else None,
    }


def _thin(held: osha_files.Held) -> list[str]:
    if not held.covered.thin:
        return []
    years = ", ".join(held.covered.thin)
    return [
        f"The part of the file that was read looks incomplete for {years}, so inspections or "
        "violations of those years can be missing."
    ]


class OshaViolationsAdapter(SourceAdapter):
    provider_id = PROVIDER
    discovery_hosts = (osha_files.HOST, osha_api.HOST)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._files = osha_files.OshaFiles(settings, http, PROVIDER)
        self._api = osha_api.DolApi(settings, http, PROVIDER)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"inspections.search", "inspections.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OSHA inspections and fines",
            description=(
                "Workplace safety inspections by federal and state OSHA offices, with each "
                "violation and fine, by company, trade, place and date. Inspections since "
                "2016 from the Labor Department's enforcement files. Older ones need a free key. "
                "The first search of a day reads 600 MB and takes about half a minute."
            ),
            homepage=_PORTAL,
            license="US government work",
            attribution="US Department of Labor, Occupational Safety and Health Administration",
            capabilities=(
                CapabilityDescriptor(
                    id="inspections.search",
                    summary=(
                        "Which companies did OSHA inspect in this state or trade, how many "
                        "violations did it find and how much were the fines?"
                    ),
                    input_model=InspectionSearch,
                ),
                CapabilityDescriptor(
                    id="inspections.get",
                    summary=(
                        "Read one OSHA inspection with every violation, the safety rule, its "
                        "type and its fine."
                    ),
                    input_model=InspectionGet,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, InspectionSearch):
            return await self._search(options)
        if isinstance(options, InspectionGet):
            return await self._get(options)
        raise UpstreamError(f"Unsupported request: {capability_id}")

    async def _search(self, options: InspectionSearch) -> AdapterResult:
        since = options.opened_from.isoformat() if options.opened_from else None
        until = options.opened_to.isoformat() if options.opened_to else None
        if since is None and (until is None or until >= RECENT):
            since = RECENT
        before = since is None or since < OLDER
        if until and until < OLDER:
            return await self._only_older(options)
        held = await self._files.since(RECENT if since and since >= RECENT else OLDER)
        total, rows = held.table.search(
            osha_files.Find(
                words=tuple(_words(options.company_name or "")),
                state=options.state,
                city=options.city,
                zip_code=options.zip_code,
                naics=options.naics,
                kinds=self._kinds(options),
                since=max(since or OLDER, OLDER),
                until=until,
                min_penalty=options.min_penalty,
                violations_only=options.violations_only,
                sort=options.sort,
                limit=options.limit,
                offset=options.offset,
            )
        )
        told = held.table.violations([cast(int, row["activity_nr"]) for row in rows])
        by_number = {number: _violations(cited, []) for number, cited in told.items()}
        found = [_inspection(row, by_number.get(str(row["activity_nr"]))) for row in rows]
        notes = [_FINES, *_thin(held), CHUNK_NOTE]
        older: list[Json] = []
        extra: Json = {}
        keyless = before and not self._api.ready
        if keyless:
            notes.append(NO_KEY)
        elif before and not options.offset:
            notes.append(_API_GAPS)
            try:
                older, more = await self._older(options)
                extra = {
                    "older_inspections": cast(JsonValue, older), "older_may_follow": more,
                }  # fmt: skip
                notes.append("Set opened_to to 2015-12-31 to page through the older ones.")
            except PergamonError as exc:
                note_unread()
                notes.append(f"The years before 2016 could not be read. {exc.message}")
        elif since == RECENT and options.opened_from is None:
            notes.append("Only inspections since 2021 were searched. Set opened_from for older.")
        following = options.offset + len(found)
        return AdapterResult(
            data={
                "query": options.company_name,
                "state": options.state,
                "total_matches": total,
                "returned_count": len(found),
                "inspections": cast(JsonValue, found),
                **extra,
                "covers": _covers(held),
                **_indexed(held),
                "not_a_clean_record": _NOT_CLEAN,
                "note": " ".join(notes),
            },
            source_urls=[INSPECTIONS_URL, VIOLATIONS_URL, *([_PORTAL] if older else [])],
            primitives=cast(list[Primitive], [_event(row) for row in (*found, *older)]),
            page=Page(next_cursor=str(following) if following < total else None, total=total),
            partial=keyless,
            **({"retry_helps": False} if keyless else {}),
        )

    @staticmethod
    def _kinds(options: InspectionSearch) -> tuple[str, ...]:
        return tuple(code for code, name in _REASONS.items() if name == options.reason)

    async def _older(self, options: InspectionSearch) -> tuple[list[Json], bool]:
        """Inspections opened before 2016, from the API, the newest first."""
        words = _words(options.company_name or "")
        last = date.fromisoformat(OLDER) - date.resolution
        rows = await self._api.inspections(
            osha_api.filters(
                words=words,
                state=options.state,
                city=options.city,
                zip_code=options.zip_code,
                naics=options.naics,
                kinds=self._kinds(options),
                since=options.opened_from,
                until=min(options.opened_to or last, last),
            ),
            state=options.state,
            words=words,
            limit=options.limit,
            offset=options.offset,
        )
        numbers = [str(row["activity_nr"]) for row in rows]
        told = await self._api.violations(numbers)
        history = await self._api.history(numbers)
        found = [
            _inspection(
                row,
                _violations(told.get(number, []), history.get(number, []))
                if number in told or number in history
                else None,
            )
            for row, number in zip(rows, numbers, strict=True)
        ]
        kept = [
            row
            for row in found
            if (not options.violations_only or row["violation_count"])
            and cast(float, row["total_current_penalty"] or 0) >= (options.min_penalty or 0)
        ]
        return kept, len(rows) >= options.limit

    async def _only_older(self, options: InspectionSearch) -> AdapterResult:
        found, more = await self._older(options)
        notes = [
            _FINES,
            _API_GAPS,
            CHUNK_NOTE,
            "The newest come first, and the API gives no total.",
        ]
        if options.violations_only or options.min_penalty:
            notes.append("A page can hold fewer rows, because the fines are checked after it.")
        return AdapterResult(
            data={
                "query": options.company_name,
                "state": options.state,
                "total_matches": None,
                "returned_count": len(found),
                "inspections": cast(JsonValue, found),
                "more_may_follow": more,
                **_indexed(None),
                "not_a_clean_record": _NOT_CLEAN,
                "note": " ".join(notes),
            },
            source_urls=[_PORTAL],
            primitives=[_event(row) for row in found],
            page=Page(next_cursor=str(options.offset + options.limit) if more else None),
        )

    async def _get(self, options: InspectionGet) -> AdapterResult:
        number = options.activity_nr.partition(".")[0].lstrip("0") or "0"
        held = await self._files.since(RECENT)
        row = held.table.inspection(int(number))
        history: list[Json] = []
        notes = ["fine_usd is what is due now. Deleted violations are left out."]
        if row:
            whole: osha_files.Held | None = held
            if str(row["open_date"]) < RECENT:
                whole = await if_read(self._files.since(OLDER))
            if whole:
                held = whole
                row = held.table.inspection(int(number)) or row
                rows = held.table.violations([int(number)]).get(number)
            else:
                rows = None
                notes.append(
                    "The file of violations could not be read back to that year just now, so the "
                    "violations and fines are not known."
                )
            urls = [INSPECTIONS_URL, VIOLATIONS_URL]
            notes += _thin(held)
            if rows and self._api.ready:
                try:
                    history = (await self._api.history([number])).get(number, [])
                    urls.append(_PORTAL)
                except PergamonError as exc:
                    note_unread()
                    notes.append(f"The history of the case could not be read. {exc.message}")
            elif rows:
                notes.append("The history of the case was not read. It needs PERGAMON_DOL_API_KEY.")
            # The file is newer than the API, so the history adds steps and no violations.
            listed = {str(one.get("citation_id")) for one in rows or []}
            history = [step for step in history if str(step.get("citation_id")) in listed]
        elif self._api.ready:
            row = await self._api.inspection(number)
            if row is None:
                raise ResourceNotFound(
                    f"The Labor Department's open data has no inspection {number}"
                )
            told = await if_read(self._api.violations([number]))
            past = await if_read(self._api.history([number]))
            rows, history = (told or {}).get(number), (past or {}).get(number, [])
            urls = [_PORTAL]
            notes.append(_API_GAPS)
            if told is None or past is None:
                what = "violations" if told is None else "history of the case"
                notes.append(f"The {what} could not be read just now.")
        else:
            raise ProviderNotConfigured(
                f"No inspection {number} opened since 2016 is in the Labor Department's file. "
                f"{NO_KEY}"
            )
        known = _violations(rows or [], history) if rows is not None or history else None
        found = _inspection(row, known)
        return AdapterResult(
            data={
                "inspection": found,
                "violations": cast(JsonValue, known or []),
                "not_a_clean_record": _NOT_CLEAN,
                "note": " ".join(notes),
            },
            source_urls=[*urls, str(found["source_url"])],
            primitives=[_event(found)],
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [OshaViolationsAdapter(settings, http)]
