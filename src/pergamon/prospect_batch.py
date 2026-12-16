"""Batch a local CSV list of companies through the named ``prospect`` workflow.

The batch runner is the bridge between a caller's own company list and the public
agent entry point: every input row becomes one :func:`pergamon.agent.run_agent`
call with ``query="workflow prospect"``, the company query from the ``name``
column, the required ``location``, optional ``website`` and ``phone`` hints and
``mode="company"``. Nothing here contacts a publisher on its own — a preview run
never leaves the local plan, and a live run reaches publishers only through
``run_agent`` and then exports the cited flat CSV from the same saved session.

Every input row is kept: original row number, ``id``, name, location, hints,
per-row status, failure reasons and every returned candidate row, so duplicates
and conflicting evidence survive. The typed :class:`BatchReport` is the JSON
contract; ``failed`` and ``empty`` are never success.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

from pergamon.agent import AgentRequest, run_agent
from pergamon.errors import InvalidOptions
from pergamon.prospect_identity import ListingRecord, compare_listings
from pergamon.research import Limit, Research
from pergamon.sessions import SessionStore
from pergamon.tables import _csv_text
from pergamon.workflow_models import WorkflowReport

_QUERY = "workflow prospect"
_PREFIX = "prospect_"
_INPUT_COLUMNS = (
    "input_row",
    "input_id",
    "input_name",
    "input_location",
    "input_website",
    "input_phone",
    "input_status",
    "input_errors",
)

BatchStatus = Literal["complete", "partial", "failed", "preview", "empty"]

# Mirrors AgentReply.status. A preview reply is the offline plan check; the others
# are what a live run can return for one row.
RowStatus = Literal[
    "complete",
    "partial",
    "empty",
    "failed",
    "preview",
    "clarify",
    "unavailable",
    "unsupported",
    "review",
]

_LIMIT = TypeAdapter(Limit)


class LicenseSite(BaseModel, extra="forbid"):
    """Fields from a local license export. The event's row_key remains the input ID."""

    event_date: str
    address: str
    account_number: str


class BatchRow(BaseModel, extra="forbid"):
    """One input row and everything the batch observed for it, in input order."""

    row: int = Field(
        ge=1,
        description="Original 1-based record number in the input CSV; the header is row 1.",
    )
    id: str | None = Field(default=None, description="Optional caller identifier, kept verbatim.")
    name: str | None = Field(default=None, description="Company query from the name column.")
    location: str | None = Field(
        default=None, description="Required city and state or postal code."
    )
    website: str | None = Field(default=None, description="Optional company website hint.")
    phone: str | None = Field(default=None, description="Optional company phone hint.")
    site: LicenseSite | None = None
    status: RowStatus = Field(description="The agent reply status including any site mismatch.")
    errors: list[str] = Field(
        default_factory=list,
        description="Validation reasons and source failures, preserved verbatim.",
    )
    candidates: list[dict[str, str]] = Field(
        default_factory=list,
        description="Every returned candidate row: live rows are the cited export CSV rows "
        "verbatim, one entry per distinct site prospect. Duplicates are kept.",
    )
    candidate_count: int = Field(
        default=0, ge=0, description="Number of returned candidate rows; mirrors candidates."
    )


class BatchReport(BaseModel, extra="forbid"):
    """Typed batch outcome. ``failed`` and ``empty`` are never success."""

    status: BatchStatus = Field(
        description="complete when all rows completed, partial with gaps or conflicts, "
        "failed when none did and any row failed, empty when no row found anything, and "
        "preview when nothing ran."
    )
    run: bool = Field(description="False for the offline preview pass over the whole list.")
    rows: list[BatchRow] = Field(description="Every input row, in input order.")

    def csv(self) -> str:
        """Flat CSV over the whole batch: every input row, then every cited column.

        The returned export columns are prefixed with ``prospect_`` so they can never
        collide with the input cells, and every cell is spreadsheet-safe. A row with
        no candidates still keeps its input line, so nothing from the list is lost.
        """
        if not self.rows:
            raise InvalidOptions("No prospect rows to export. Inspect the JSON report for details.")
        returned = sorted(
            {column for row in self.rows for candidate in row.candidates for column in candidate}
        )
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        extra = list(LicenseSite.model_fields) if any(row.site for row in self.rows) else []
        writer.writerow(
            [
                *_INPUT_COLUMNS,
                *("input_" + k for k in extra),
                *(_PREFIX + column for column in returned),
            ]
        )
        for row in self.rows:
            inputs = [
                str(row.row),
                _csv_text(row.id),
                _csv_text(row.name),
                _csv_text(row.location),
                _csv_text(row.website),
                _csv_text(row.phone),
                row.status,
                _csv_text(" | ".join(row.errors)),
                *(_csv_text(getattr(row.site, k)) if row.site else "" for k in extra),
            ]
            if not row.candidates:
                writer.writerow([*inputs, *("" for _ in returned)])
                continue
            for candidate in row.candidates:
                writer.writerow(
                    [*inputs, *(_csv_text(candidate.get(column)) for column in returned)]
                )
        return stream.getvalue()


class _Parsed(NamedTuple):
    """One input row after trimming, before the agent runs."""

    row: int
    id: str | None
    name: str | None
    location: str | None
    website: str | None
    phone: str | None
    errors: list[str]
    site: LicenseSite | None


class _Table(NamedTuple):
    columns: dict[str, int]
    records: list[tuple[int, list[str]]]


def _cell(record: list[str], index: int | None) -> str | None:
    if index is None or index >= len(record):
        return None
    return record[index].strip() or None


def _read_table(path: Path) -> _Table:
    """Parse the caller's CSV. Headers match case-insensitively; unknown columns are ignored."""
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
            if header is None:
                return _Table({}, [])
            columns = {cell.strip().lower(): index for index, cell in enumerate(header)}
            records = [
                (number, record)
                for number, record in enumerate(reader, start=2)
                if any(cell.strip() for cell in record)
            ]
    except (OSError, UnicodeError, csv.Error) as error:
        raise InvalidOptions(f"Could not read the prospect list {path}: {error}") from error
    return _Table(columns, records)


def _parsed(number: int, record: list[str], columns: dict[str, int]) -> _Parsed:
    name = _cell(record, columns.get("name"))
    location = _cell(record, columns.get("location"))
    event = None
    identifier = _cell(record, columns.get("id"))
    if (
        not {"name", "location"} & columns.keys()
        and {
            "row_key",
            "title",
            "city",
            "state",
            "address",
            "event_date",
            "license_id",
            "account_number",
        }
        <= columns.keys()
    ):
        identifier = _cell(record, columns["row_key"])
        name = _cell(record, columns["title"])
        city, state = _cell(record, columns["city"]), _cell(record, columns["state"])
        if city and state:
            location = f"{city}, {state}"
        event = LicenseSite(
            event_date=_cell(record, columns["event_date"]) or "",
            address=_cell(record, columns["address"]) or "",
            account_number=_cell(record, columns["account_number"]) or "",
        )
    errors: list[str] = []
    if name is None:
        errors.append("A company name is required in the 'name' column.")
    if location is None:
        errors.append("A location is required in the 'location' column.")
    return _Parsed(
        row=number,
        id=identifier,
        site=event,
        name=name,
        location=location,
        website=None if event else _cell(record, columns.get("website")),
        phone=None if event else _cell(record, columns.get("phone")),
        errors=errors,
    )


def _row(
    parsed: _Parsed, *, status: RowStatus, errors: list[str], candidates: list[dict[str, str]]
) -> BatchRow:
    if parsed.site and candidates:
        # A directory candidate needs a matching site before linking it to an event.
        city, _, state = (parsed.location or "").partition(",")
        origin = ListingRecord(
            name=parsed.name or "", address=parsed.site.address, city=city, state=state
        )
        for candidate in candidates:
            listing = ListingRecord(
                name=candidate.get("title", ""), address=candidate.get("headquarters")
            )
            decision = compare_listings(origin, listing)
            candidate["site_match"] = decision.status
            candidate["site_reason"] = decision.reason
            if decision.status != "match" and status == "complete":
                status = "partial"
    return BatchRow(
        row=parsed.row,
        site=parsed.site,
        id=parsed.id,
        name=parsed.name,
        location=parsed.location,
        website=parsed.website,
        phone=parsed.phone,
        status=status,
        errors=errors,
        candidates=candidates,
        candidate_count=len(candidates),
    )


def _reason(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"


def _source_failures(report: WorkflowReport) -> list[str]:
    return [
        f"{source.call.provider}/{source.call.capability}: "
        f"{source.error.code}: {source.error.message}"
        for source in report.sources
        if source.error is not None
    ]


def _csv_candidates(text: str) -> list[dict[str, str]]:
    """Parse the cited flat CSV export. Every returned column and row is kept verbatim."""
    reader = csv.DictReader(io.StringIO(text, newline=""))
    return [
        {
            key: value if value is not None else ""
            for key, value in record.items()
            if key is not None
        }
        for record in reader
    ]


async def _run_row(service: Research, parsed: _Parsed, *, run: bool, limit: int) -> BatchRow:
    if parsed.errors:
        return _row(parsed, status="failed", errors=parsed.errors, candidates=[])
    store = SessionStore()
    inputs: dict[str, JsonValue] = {"mode": "company"}
    if parsed.name is not None:
        inputs["query"] = parsed.name
    if parsed.location is not None:
        inputs["location"] = parsed.location
    if parsed.website is not None:
        inputs["website"] = parsed.website
    if parsed.phone is not None:
        inputs["phone"] = parsed.phone
    request = AgentRequest(query=_QUERY, inputs=inputs, preview=not run, limit=limit)
    try:
        reply = await run_agent(service, store, request)
    except Exception as error:
        return _row(parsed, status="failed", errors=[_reason(error)], candidates=[])
    status = reply.status
    errors: list[str] = []
    if status not in ("complete", "partial", "empty", "preview"):
        errors.append(reply.guidance)
    if reply.result is not None and status in ("empty", "partial"):
        errors.extend(reply.result.coverage.limitations)
    if reply.failure is not None:
        errors.extend(_source_failures(reply.failure))
    candidates: list[dict[str, str]] = []
    if run and status in ("complete", "partial"):
        export = reply.export
        if export is None:
            status = "failed"
            errors.append("The completed research returned no export request for the cited CSV.")
        else:
            try:
                exported = await run_agent(service, store, export)
            except Exception as error:
                status = "failed"
                errors.append(f"The cited CSV export failed. {_reason(error)}")
            else:
                if exported.csv is None:
                    status = "failed"
                    errors.append("The cited CSV export returned no data.")
                else:
                    candidates = _csv_candidates(exported.csv)
    return _row(parsed, status=status, errors=errors, candidates=candidates)


def _aggregate(rows: list[BatchRow], *, run: bool) -> BatchStatus:
    if not rows:
        return "empty"
    if not run:
        return "preview" if any(r.status == "preview" for r in rows) else "failed"
    good = ("complete", "partial")
    if all(row.status == "complete" for row in rows):
        return "complete"
    if any(row.status in good for row in rows):
        return "partial"
    return "failed" if any(row.status != "empty" for row in rows) else "empty"


async def batch(service: Research, path: Path, *, run: bool = False, limit: int = 3) -> BatchReport:
    """Run the named ``prospect`` workflow once per row of a local CSV list.

    ``path`` is the caller's CSV: ``name`` and ``location`` columns are required,
    ``id``, ``website`` and ``phone`` hints are optional. Every data row is kept with
    its original row number (the header is row 1), duplicates included. Each processed
    row gets one isolated memory session store and rows run one at a time. With
    ``run=False`` (the default) every request is a preview: no publisher is contacted
    and the report is ``preview``. A live run exports the cited flat CSV through the
    returned session export; :meth:`BatchReport.csv` renders it with every returned
    column prefixed and spreadsheet-safe input cells. Validation and source failures
    stay per row as reasons; ``failed`` and ``empty`` are never success.
    """
    try:
        _LIMIT.validate_python(limit)
    except ValidationError as error:
        raise InvalidOptions(f"Invalid batch limit: {error}") from error
    table = _read_table(path)
    rows = [
        await _run_row(service, _parsed(number, record, table.columns), run=run, limit=limit)
        for number, record in table.records
    ]
    return BatchReport(status=_aggregate(rows, run=run), run=run, rows=rows)
