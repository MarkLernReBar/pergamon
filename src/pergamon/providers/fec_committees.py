"""PAC and party committee totals from the FEC's two-year PAC and party summary file.

The Federal Election Commission publishes one pipe-delimited summary file per
two-year cycle. This adapter downloads that file, checks its structure, and
answers one narrow question: what total receipts, total disbursements, cash
and coverage end date did the FEC publish for a PAC or party committee, found
by full committee ID or by an unambiguous name. It reads committee-level
summary rows only. The file holds no donor, individual or contact data, and the
adapter exposes none.
"""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter

FEC_HOST = "www.fec.gov"
# The FEC redirects /files/bulk-downloads/ to its public S3 bucket. The gateway
# re-checks every redirect hop against this list.
FEC_DOWNLOAD_HOST = "cg-519a459a-0ea3-42c2-b7bc-fa1143481f74.s3-us-gov-west-1.amazonaws.com"
FEC_HOSTS = (FEC_HOST, FEC_DOWNLOAD_HOST)

DESCRIPTION_URL = (
    f"https://{FEC_HOST}/campaign-finance-data/pac-and-party-summary-file-description/"
)
BULK_DATA_URL = f"https://{FEC_HOST}/data/browse-data/?tab=bulk-data"
SALE_OR_USE_URL = f"https://{FEC_HOST}/updates/sale-or-use-contributor-information/"

# Cycles whose files were downloaded and checked against the documented 27-column layout.
SupportedCycle = Literal[2020, 2022, 2024, 2026]
SUPPORTED_CYCLES: tuple[int, ...] = (2020, 2022, 2024, 2026)

LICENSE = (
    "U.S. Federal Election Commission public record. The FEC states that the names and "
    "addresses of individual contributors may not be sold or used for commercial purposes "
    "or to solicit contributions or donations "
    f"({SALE_OR_USE_URL}). This file holds committee-level summaries only and contains no "
    "contributor names or addresses."
)
ATTRIBUTION = "Federal Election Commission, PAC and party summary file"

# Compressed download cap and the cap on the one member's inflated size. The gateway
# also enforces Settings.max_response_bytes on the download itself.
_MAX_MEMBER_BYTES = 12_000_000
_MAX_ROWS = 60_000
_RESULT_TTL_SECONDS = 21_600
_COLUMNS = 27

# Committee types of the PAC and party families. The file also carries other filer
# types (candidate committees, independent expenditors, communication filers); this
# adapter does not return those.
_TYPE_LABELS: dict[str, str] = {
    "N": "PAC - nonqualified",
    "Q": "PAC - qualified",
    "O": "Independent expenditure-only committee (Super PAC)",
    "V": "Hybrid PAC with non-contribution account - nonqualified",
    "W": "Hybrid PAC with non-contribution account - qualified",
    "X": "Party - nonqualified",
    "Y": "Party - qualified",
}
_OTHER_TYPE_LABELS: dict[str, str] = {
    "C": "Communication cost",
    "D": "Delegate committee",
    "E": "Electioneering communication",
    "H": "House",
    "I": "Independent expenditor (person or group)",
    "P": "Presidential",
    "S": "Senate",
    "U": "Single-candidate independent expenditure",
    "Z": "National party non-federal account",
}
_DESIGNATION_LABELS: dict[str, str] = {
    "A": "Authorized by a candidate",
    "B": "Lobbyist/registrant PAC",
    "D": "Leadership PAC",
    "J": "Joint fundraiser",
    "P": "Principal campaign committee of a candidate",
    "U": "Unauthorized",
}
_FREQUENCY_LABELS: dict[str, str] = {
    "A": "Administratively terminated",
    "D": "Debt",
    "M": "Monthly filer",
    "Q": "Quarterly filer",
    "T": "Terminated",
    "W": "Waived",
}

# Field names in file order, positions 6-26 (zero-based 5-25). Documented at DESCRIPTION_URL.
_AMOUNT_FIELDS: tuple[str, ...] = (
    "total_receipts",
    "transfers_from_affiliates",
    "individual_contributions",
    "other_committee_contributions",
    "candidate_contributions",
    "candidate_loans",
    "total_loans_received",
    "total_disbursements",
    "transfers_to_affiliates",
    "individual_refunds",
    "other_committee_refunds",
    "candidate_loan_repayments",
    "loan_repayments",
    "cash_beginning_of_period",
    "cash_close_of_period",
    "debts_owed_by",
    "nonfederal_transfers_received",
    "contributions_to_other_committees",
    "independent_expenditures",
    "party_coordinated_expenditures",
    "nonfederal_share_expenditures",
)

_COMMITTEE_ID = re.compile(r"^C\d{8}$")
_AMOUNT = re.compile(r"^-?(?:\d+(?:\.\d+)?|\.\d+)$")
_DATE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_CODE = re.compile(r"^[A-Z0-9]$")
_NON_TEXT = re.compile(r"[^0-9A-Z]+")
_MEMBER = re.compile(r"^webk(\d{2})\.txt$")


def _normalize_name(value: str) -> str:
    return _NON_TEXT.sub(" ", value.upper()).strip()


class CommitteeTotalsOptions(BaseModel, extra="forbid"):
    """Look up one committee by full ID, or search by name, within one cycle file."""

    committee_id: str | None = Field(
        default=None,
        description="Full 9-character FEC committee ID, for example C00000000.",
        pattern=r"^C\d{8}$",
    )
    name: str | None = Field(
        default=None,
        min_length=3,
        max_length=200,
        description=(
            "Committee name. An exact name, or a name whose words all appear in exactly "
            "one committee name, resolves. Anything else returns the candidates and no totals."
        ),
    )
    cycle: SupportedCycle = Field(
        default=2024,
        description="Ending year of the FEC two-year cycle file: 2020, 2022, 2024 or 2026.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=25,
        description="Most candidates to list when a name matches more than one committee.",
    )

    @field_validator("committee_id", mode="before")
    @classmethod
    def _upper_id(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _one_selector(self) -> CommitteeTotalsOptions:
        if (self.committee_id is None) == (self.name is None):
            raise ValueError("provide exactly one of committee_id or name")
        if self.name is not None and len(_normalize_name(self.name)) < 3:
            raise ValueError("name must contain at least three letters or digits")
        return self


@dataclass(frozen=True, slots=True)
class _Row:
    committee_id: str
    name: str
    committee_type: str
    designation: str | None
    filing_frequency: str | None
    amounts: tuple[Decimal | None, ...]
    coverage_end: date | None
    normalized_name: str
    tokens: frozenset[str]

    @property
    def in_scope(self) -> bool:
        return self.committee_type in _TYPE_LABELS


@dataclass(frozen=True, slots=True)
class _Snapshot:
    cycle: int
    rows: tuple[_Row, ...]
    by_id: dict[str, _Row]
    requested_url: str
    resolved_url: str
    member: str
    member_bytes: int
    upstream_status: int


def _bad(cycle: int, message: str) -> UpstreamError:
    return UpstreamError(f"FEC PAC and party summary file for {cycle}: {message}")


def _unzip_member(content: bytes, cycle: int) -> tuple[str, bytes]:
    """Return the one expected text member, validated before any decompression."""
    expected = f"webk{cycle % 100:02d}.txt"
    if not content.startswith(b"PK\x03\x04"):
        raise _bad(cycle, "download is not a ZIP archive")
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise _bad(cycle, "download is not a readable ZIP archive") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) != 1:
            raise _bad(cycle, f"archive holds {len(infos)} members, expected exactly one")
        info = infos[0]
        if info.filename != expected or _MEMBER.match(info.filename) is None:
            raise _bad(cycle, f"archive member is not {expected}")
        if info.flag_bits & 0x1:
            raise _bad(cycle, "archive member is encrypted")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _bad(cycle, "archive member uses an unsupported compression method")
        if info.file_size <= 0 or info.file_size > _MAX_MEMBER_BYTES:
            raise _bad(cycle, "archive member size is outside the accepted range")
        try:
            with archive.open(info) as handle:
                data = handle.read(_MAX_MEMBER_BYTES + 1)
        except (zipfile.BadZipFile, zlib.error, OSError, EOFError) as exc:
            raise _bad(cycle, "archive member could not be read") from exc
    if len(data) != info.file_size:
        raise _bad(cycle, "archive member size does not match its header")
    return info.filename, data


def _parse_rows(data: bytes, cycle: int) -> tuple[_Row, ...]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _bad(cycle, "file is not valid UTF-8") from exc
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise _bad(cycle, "file has no records")
    if len(lines) > _MAX_ROWS:
        raise _bad(cycle, "file has more records than the accepted maximum")
    rows: list[_Row] = []
    seen: set[str] = set()
    for number, line in enumerate(lines, start=1):
        fields = line.split("|")
        if len(fields) != _COLUMNS:
            raise _bad(cycle, f"line {number} has {len(fields)} fields, expected {_COLUMNS}")
        committee_id = fields[0]
        if _COMMITTEE_ID.match(committee_id) is None:
            raise _bad(cycle, f"line {number} has an invalid committee ID")
        if committee_id in seen:
            raise _bad(cycle, f"committee {committee_id} appears more than once")
        seen.add(committee_id)
        name = fields[1].strip()
        if not name or len(name) > 200:
            raise _bad(cycle, f"line {number} has an invalid committee name")
        committee_type = fields[2]
        if _CODE.match(committee_type) is None:
            raise _bad(cycle, f"line {number} has an invalid committee type")
        designation = _optional_code(fields[3], cycle, number, "committee designation")
        frequency = _optional_code(fields[4], cycle, number, "filing frequency")
        amounts = tuple(
            _amount(fields[5 + index], cycle, number, _AMOUNT_FIELDS[index])
            for index in range(len(_AMOUNT_FIELDS))
        )
        normalized = _normalize_name(name)
        rows.append(
            _Row(
                committee_id=committee_id,
                name=name,
                committee_type=committee_type,
                designation=designation,
                filing_frequency=frequency,
                amounts=amounts,
                coverage_end=_coverage_date(fields[26], cycle, number),
                normalized_name=normalized,
                tokens=frozenset(normalized.split()),
            )
        )
    return tuple(rows)


def _optional_code(value: str, cycle: int, number: int, label: str) -> str | None:
    if value == "":
        return None
    if _CODE.match(value) is None:
        raise _bad(cycle, f"line {number} has an invalid {label}")
    return value


def _amount(value: str, cycle: int, number: int, label: str) -> Decimal | None:
    if value == "":
        return None
    if _AMOUNT.match(value) is None:
        raise _bad(cycle, f"line {number} has an invalid {label} amount")
    try:
        return Decimal(value)
    except InvalidOperation as exc:  # pragma: no cover - the pattern already admits only decimals
        raise _bad(cycle, f"line {number} has an invalid {label} amount") from exc


def _coverage_date(value: str, cycle: int, number: int) -> date | None:
    if value == "":
        return None
    if _DATE.match(value) is None:
        raise _bad(cycle, f"line {number} has an invalid coverage end date")
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError as exc:
        raise _bad(cycle, f"line {number} has an invalid coverage end date") from exc


def _money(value: Decimal | None) -> str | None:
    """Exact decimal text as published, without exponent or float rounding."""
    return None if value is None else format(value, "f")


def _label(table: dict[str, str], code: str | None) -> str | None:
    return table.get(code) if code is not None else None


def _type_label(code: str) -> str | None:
    return _TYPE_LABELS.get(code) or _OTHER_TYPE_LABELS.get(code)


def _identity(row: _Row) -> dict[str, JsonValue]:
    return {
        "committee_id": row.committee_id,
        "name": row.name,
        "committee_type": row.committee_type,
        "committee_type_label": _type_label(row.committee_type),
        "designation": row.designation,
        "designation_label": _label(_DESIGNATION_LABELS, row.designation),
        "filing_frequency": row.filing_frequency,
        "filing_frequency_label": _label(_FREQUENCY_LABELS, row.filing_frequency),
    }


def _totals_record(row: _Row) -> dict[str, JsonValue]:
    reported = any(amount is not None for amount in row.amounts) or row.coverage_end is not None
    totals: dict[str, JsonValue] = {
        field: _money(amount) for field, amount in zip(_AMOUNT_FIELDS, row.amounts, strict=True)
    }
    record = _identity(row)
    record["totals_reported"] = reported
    record["coverage_end_date"] = row.coverage_end.isoformat() if row.coverage_end else None
    record["totals"] = totals
    return record


class FECCommitteesAdapter(SourceAdapter):
    provider_id = "fec-committees"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"totals.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FEC PAC and Party Committee Totals",
            description=(
                "Historical receipts, disbursements, cash, coverage end date and basic ID of a "
                "PAC or party committee in the FEC's two-year PAC and party summary file, found "
                "by full committee ID or by an unambiguous name. Committee-level totals only."
            ),
            homepage=DESCRIPTION_URL,
            license=LICENSE,
            attribution=ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="totals.search",
                    summary=(
                        "Look up a PAC or party committee's published total receipts, total "
                        "disbursements and coverage end date for cycle 2020, 2022, 2024 or "
                        "2026, by full committee ID or unambiguous name."
                    ),
                    input_model=CommitteeTotalsOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "totals.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(CommitteeTotalsOptions, options)
        snapshot = await self._download(search.cycle)
        if search.committee_id is not None:
            return self._by_id(snapshot, search)
        return self._by_name(snapshot, search)

    async def _download(self, cycle: int) -> _Snapshot:
        requested = f"https://{FEC_HOST}/files/bulk-downloads/{cycle}/webk{cycle % 100:02d}.zip"
        result: HttpResult = await self._http.get(requested, allowed_hosts=FEC_HOSTS)
        ensure_success(result, provider=self.provider_id)
        content_type = (result.header("content-type") or "").split(";")[0].strip().lower()
        if content_type not in {
            "application/zip",
            "application/x-zip-compressed",
            "application/octet-stream",
        }:
            raise _bad(cycle, f"unexpected content type {content_type or 'missing'}")
        member, data = _unzip_member(result.content, cycle)
        rows = _parse_rows(data, cycle)
        return _Snapshot(
            cycle=cycle,
            rows=rows,
            by_id={row.committee_id: row for row in rows},
            requested_url=requested,
            resolved_url=result.source_url(),
            member=member,
            member_bytes=len(data),
            upstream_status=result.status_code,
        )

    def _by_id(self, snapshot: _Snapshot, options: CommitteeTotalsOptions) -> AdapterResult:
        committee_id = cast(str, options.committee_id)
        row = snapshot.by_id.get(committee_id)
        lookup: dict[str, JsonValue] = {
            "by": "committee_id",
            "committee_id": committee_id,
            "match_basis": "committee_id",
        }
        committees: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        if row is None:
            lookup["status"] = "not_found"
            lookup["reason"] = (
                f"{committee_id} is not in the FEC PAC and party summary file for the "
                f"{snapshot.cycle} cycle. It may be registered under another cycle or file as "
                "another committee type."
            )
        elif not row.in_scope:
            # Identify nothing beyond the ID and type code: these rows can be individuals.
            lookup["status"] = "out_of_scope"
            lookup["committee_type"] = row.committee_type
            lookup["committee_type_label"] = _type_label(row.committee_type)
            lookup["reason"] = (
                f"{committee_id} is in the {snapshot.cycle} file but its committee type is not "
                "a PAC or party type, so this operation does not return it."
            )
        else:
            lookup["status"] = "found"
            committees.append(_totals_record(row))
            primitives.append(self._primitive(snapshot, row))
        return self._result(snapshot, options, lookup, committees, primitives, len(committees))

    def _by_name(self, snapshot: _Snapshot, options: CommitteeTotalsOptions) -> AdapterResult:
        name = cast(str, options.name)
        target = _normalize_name(name)
        words = frozenset(target.split())
        scoped = [row for row in snapshot.rows if row.in_scope]
        matches = [row for row in scoped if row.normalized_name == target]
        basis = "exact_name"
        if not matches:
            basis = "all_words_in_name"
            matches = [row for row in scoped if words <= row.tokens]

        def same_tier(row: _Row) -> bool:
            if basis == "exact_name":
                return row.normalized_name == target
            return words <= row.tokens

        out_of_scope = sum(1 for row in snapshot.rows if not row.in_scope and same_tier(row))
        lookup: dict[str, JsonValue] = {
            "by": "name",
            "name": name,
            "match_basis": basis,
            "out_of_scope_matches": out_of_scope,
        }
        if out_of_scope:
            lookup["note"] = (
                f"{out_of_scope} other row(s) in the file match this name at the same level but "
                "are not PAC or party committee types, so they are not returned."
            )
        committees: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        if len(matches) == 1:
            row = matches[0]
            lookup["status"] = "found"
            committees.append(_totals_record(row))
            primitives.append(self._primitive(snapshot, row))
        elif matches:
            lookup["status"] = "ambiguous"
            lookup["reason"] = (
                f"{len(matches)} PAC or party committees match this name. No totals are "
                "returned; repeat the call with one committee_id."
            )
            for row in matches[: options.limit]:
                committees.append(_identity(row))
                primitives.append(self._primitive(snapshot, row, with_totals=False))
        else:
            lookup["status"] = "not_found"
            lookup["match_basis"] = None
            lookup["reason"] = (
                f"No PAC or party committee name in the {snapshot.cycle} file matches this name "
                "exactly or contains all of its words."
            )
        return self._result(snapshot, options, lookup, committees, primitives, len(matches))

    def _primitive(self, snapshot: _Snapshot, row: _Row, *, with_totals: bool = True) -> Primitive:
        attributes: dict[str, JsonValue] = {
            "cycle": snapshot.cycle,
            "currency": "USD",
            "committee_type": row.committee_type,
            "committee_type_label": _type_label(row.committee_type),
        }
        summary = f"{_type_label(row.committee_type)}, FEC {snapshot.cycle} cycle summary"
        if with_totals:
            record = _totals_record(row)
            totals = cast(dict[str, JsonValue], record["totals"])
            attributes["totals_reported"] = record["totals_reported"]
            attributes["coverage_end_date"] = record["coverage_end_date"]
            attributes["total_receipts"] = totals["total_receipts"]
            attributes["total_disbursements"] = totals["total_disbursements"]
            attributes["cash_close_of_period"] = totals["cash_close_of_period"]
        return Organization(
            id=primitive_id(self.provider_id, snapshot.cycle, row.committee_id),
            provider=self.provider_id,
            title=row.name,
            name=row.name,
            url=snapshot.requested_url,
            summary=summary,
            identifiers={"fec_committee_id": row.committee_id},
            attributes=attributes,
        )

    def _result(
        self,
        snapshot: _Snapshot,
        options: CommitteeTotalsOptions,
        lookup: dict[str, JsonValue],
        committees: list[dict[str, JsonValue]],
        primitives: list[Primitive],
        total_matches: int,
    ) -> AdapterResult:
        in_scope = sum(1 for row in snapshot.rows if row.in_scope)
        return AdapterResult(
            data={
                "cycle": snapshot.cycle,
                "cycle_label": f"{snapshot.cycle - 1}-{snapshot.cycle}",
                "lookup": lookup,
                "committees": cast(JsonValue, committees),
                "count": len(committees),
                "total_matches": total_matches,
                "currency": "USD",
                "amounts_format": (
                    "Decimal text exactly as published, no rounding. null means the FEC "
                    "published no value, which is not the same as 0."
                ),
                "source": {
                    "file": f"webk{snapshot.cycle % 100:02d}.zip",
                    "member": snapshot.member,
                    "download_url": snapshot.requested_url,
                    "resolved_url": snapshot.resolved_url,
                    "documentation_url": DESCRIPTION_URL,
                    "bulk_data_url": BULK_DATA_URL,
                    "member_bytes": snapshot.member_bytes,
                    "rows_in_file": len(snapshot.rows),
                    "rows_in_scope": in_scope,
                },
                "scope": (
                    f"FEC PAC and party summary file for the {snapshot.cycle - 1}-"
                    f"{snapshot.cycle} cycle only. Returns PAC types N, Q, O, V, W and party "
                    "types X, Y; other filer types in the file are not returned. Committee-level "
                    "summaries only: no individuals, donors or contact data. Absence means "
                    "absence from this file, not that no such committee exists. Figures are as "
                    "published through each committee's coverage end date; a committee's later "
                    "filings, other cycles, candidate committees and state-level committees are "
                    "not covered."
                ),
            },
            source_urls=[snapshot.resolved_url],
            upstream_status=snapshot.upstream_status,
            page=Page(total=total_matches),
            primitives=primitives,
            cache_ttl_seconds=_RESULT_TTL_SECONDS,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [FECCommitteesAdapter(http)]
