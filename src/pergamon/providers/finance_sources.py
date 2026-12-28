from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Literal, Self, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import WantedName, bare_name, spellings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    number_value,
    primitive_id,
    stable_id,
    string_value,
    text_value,
)
from pergamon.primitives import Document, Entity, Observation, Organization, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import (
    as_object,
    listed,
    optional_int,
    site_fields,
    unread_note,
)

FDIC_HOSTS = ("api.fdic.gov",)
CFPB_HOSTS = ("www.consumerfinance.gov",)
TREASURY_HOSTS = ("api.fiscaldata.treasury.gov",)
FRANKFURTER_HOSTS = ("api.frankfurter.dev",)
BLS_HOSTS = ("api.bls.gov",)

FDIC_INSTITUTION_FIELDS = (
    "CERT,NAME,CITY,STALP,STNAME,ASSET,ACTIVE,WEBADDR,NAMEHCR,FED_RSSD,RSSDHCR,BKCLASS,CHRTAGNT,"
    "REPDTE"
)
FDIC_FINANCIAL_FIELDS = "CERT,REPDTE,ASSET,DEP,NETINC,LNLSNET,EQ,NUMEMP"
_STAFF_NOTE = (
    "employees is the full-time equivalent staff in the bank's own quarterly report, on "
    "employees_as_of. It counts the bank and its subsidiaries, not its holding company."
)
_ALL_BANKS = 10_000  # The FDIC lists about 4,300 active banks.
FDIC_LOCATION_FIELDS = (
    "CERT,NAME,CITY,STALP,ZIP,ADDRESS,COUNTY,MAINOFF,OFFNAME,OFFNUM,SERVTYPE_DESC,ESTYMD,ACQDATE,"
    "RUNDATE"
)
_OFFICE_FACTS = (
    "office_name", "office_number", "service_type", "office_established", "office_acquired",
    "as_of",
)
FDIC_BRANCH_DEPOSIT_FIELDS = (
    "YEAR,CERT,RSSDID,NAMEFULL,NAMEHCR,RSSDHCR,UNINUMBR,BRNUM,NAMEBR,BKMO,BRSERTYP,"
    "ADDRESBR,CITYBR,STALPBR,ZIPBR,CNTYNAMB,STCNTYBR,SIMS_LATITUDE,SIMS_LONGITUDE,DEPSUMBR"
)
FDIC_INSTITUTION_URL = "https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert}"
CFPB_COMPLAINT_URL = (
    "https://www.consumerfinance.gov/data-research/consumer-complaints/search/detail/{id}"
)


def _check_range(start: date, end: date, *, max_days: int) -> None:
    if end < start:
        raise ValueError("end date must not precede start date")
    if (end - start).days > max_days:
        raise ValueError(f"date range must not exceed {max_days} days")


def _iso_datetime(value: JsonValue | None) -> datetime | None:
    text = text_value(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except ValueError:
        return None


def _bls_observed_at(year: str | None, period: str | None) -> datetime | None:
    if not year or not year.isdigit() or not period:
        return None
    value = int(year)
    prefix, suffix = period[:1], period[1:]
    if not suffix.isdigit():
        return None
    index = int(suffix)
    if prefix == "M" and 1 <= index <= 12:
        return datetime(value, index, 1, tzinfo=UTC)
    if prefix == "M" and index == 13:
        return datetime(value, 12, 31, tzinfo=UTC)
    if prefix == "Q" and 1 <= index <= 4:
        return datetime(value, (index - 1) * 3 + 1, 1, tzinfo=UTC)
    if prefix == "S" and 1 <= index <= 2:
        return datetime(value, (index - 1) * 6 + 1, 1, tzinfo=UTC)
    return None


def _int_from(value: JsonValue | None) -> int | None:
    number = number_value(value)
    return int(number) if number is not None else None


def _identifiers(*pairs: tuple[str, str | None]) -> dict[str, str]:
    return {key: value for key, value in pairs if value}


def _report_day(value: JsonValue | None) -> str | None:
    """The day from 09/30/2026 or 20260930. The FDIC tables write it differently."""
    text = text_value(value) or ""
    for form in ("%m/%d/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(text, form).date().isoformat()
        except ValueError:
            continue
    return None


class EmptyCurrenciesOptions(BaseModel, extra="forbid"):
    pass


# --------------------------------------------------------------------------- FDIC


class FDICInstitutionSearchOptions(BaseModel, extra="forbid"):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        pattern=r'^[^"\\]+$',
        description="Name of the bank. & and and, and Natl and National, are both searched.",
    )
    state: str | None = Field(
        default=None, pattern=r"^[A-Za-z]{2}$", description="Two letters. State of the main office."
    )
    active: bool = True
    min_employees: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description="Full-time equivalent staff in the newest quarterly report.",
    )
    max_employees: int | None = Field(default=None, ge=0, le=1_000_000)
    sort_by: Literal["NAME", "ASSET", "CERT", "EMPLOYEES"] = "ASSET"
    sort_order: Literal["ASC", "DESC"] = "DESC"
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def check_staff(self) -> FDICInstitutionSearchOptions:
        low, high = self.min_employees, self.max_employees
        if low is not None and high is not None and low > high:
            raise ValueError("min_employees is larger than max_employees")
        return self


class FDICInstitutionOptions(BaseModel, extra="forbid"):
    cert: int = Field(ge=1, le=999_999)


class FDICFinancialsOptions(BaseModel, extra="forbid"):
    cert: int = Field(ge=1, le=999_999)
    report_date: date = Field(ge=date(2000, 1, 1))


class FDICLocationsOptions(BaseModel, extra="forbid"):
    cert: int = Field(ge=1, le=999_999)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class FDICBranchDepositsOptions(BaseModel, extra="forbid"):
    state: str = Field(pattern=r"^[A-Za-z]{2}$")
    year: int = Field(ge=1994)
    cert: int | None = Field(default=None, ge=1, le=999_999)
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0, le=10_000)


class FDICAdapter(SourceAdapter):
    provider_id = "fdic-banks"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "institutions.search",
            "institutions.get",
            "locations.search",
            "financials.get",
            "deposits.branches",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FDIC BankFind Suite",
            description=(
                "Search FDIC-insured institutions by name and state, and read institution, "
                "financial, and branch records by FDIC certificate number."
            ),
            homepage="https://banks.data.fdic.gov",
            license="FDIC public data via the BankFind Suite API; no registration or key required",
            attribution="Federal Deposit Insurance Corporation (FDIC)",
            capabilities=(
                CapabilityDescriptor(
                    id="institutions.search",
                    summary=(
                        "Which banks in this state have between 1,000 and 10,000 employees? Find "
                        "FDIC-insured banks by name, state and number of employees."
                    ),
                    input_model=FDICInstitutionSearchOptions,
                ),
                CapabilityDescriptor(
                    id="institutions.get",
                    summary="Get one institution by FDIC certificate number.",
                    input_model=FDICInstitutionOptions,
                ),
                CapabilityDescriptor(
                    id="financials.get",
                    summary=(
                        "Get the reported balance sheet and the number of employees of a bank for "
                        "a certificate and report date."
                    ),
                    input_model=FDICFinancialsOptions,
                ),
                CapabilityDescriptor(
                    id="locations.search",
                    summary="List branch offices reported for a certificate number.",
                    input_model=FDICLocationsOptions,
                ),
                CapabilityDescriptor(
                    id="deposits.branches",
                    summary=(
                        "List branch offices and their reported domestic deposits for a state "
                        "and June 30 Summary of Deposits survey year."
                    ),
                    input_model=FDICBranchDepositsOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "institutions.search":
            return await self._search_institutions(cast(FDICInstitutionSearchOptions, options))
        if capability_id == "institutions.get":
            return await self._get_institution(cast(FDICInstitutionOptions, options))
        if capability_id == "financials.get":
            return await self._get_financials(cast(FDICFinancialsOptions, options))
        if capability_id == "locations.search":
            return await self._search_locations(cast(FDICLocationsOptions, options))
        if capability_id == "deposits.branches":
            return await self._branch_deposits(cast(FDICBranchDepositsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get(self, path: str, params: dict[str, str | int]) -> HttpResult:
        result = await self._http.get(
            f"https://api.fdic.gov/banks/{path}",
            allowed_hosts=FDIC_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        return result

    def _institution(self, record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        cert = optional_int(record.get("CERT"))
        site = site_fields(record.get("WEBADDR"), record.get("NAME"))
        return {
            "cert": cert,
            "name": " ".join(str(record.get("NAME") or "").split()) or None,
            "city": text_value(record.get("CITY")),
            "state": text_value(record.get("STALP")),
            "state_name": text_value(record.get("STNAME")),
            "asset_thousand_usd": number_value(record.get("ASSET")),
            "active": record.get("ACTIVE") == 1,
            **site,
            "website": str(site["website"]).rstrip("/") if site["website"] else None,
            "holding_company": text_value(record.get("NAMEHCR")),
            "rssd_id": text_value(record.get("FED_RSSD")),
            "holding_company_rssd_id": text_value(record.get("RSSDHCR")),
            "bank_class": text_value(record.get("BKCLASS")),
            "chartering_authority": text_value(record.get("CHRTAGNT")),
            "employees": optional_int(record.get("NUMEMP")),
            "employees_as_of": _report_day(record.get("REPDTE")) if "NUMEMP" in record else None,
            "record_url": FDIC_INSTITUTION_URL.format(cert=cert) if cert else None,
        }

    def _institution_primitive(
        self,
        record: dict[str, JsonValue],
        certificate: str | None,
        name_match: JsonValue | None = None,
    ) -> Organization:
        institution = self._institution(record)
        cert = institution["cert"]
        name = string_value(institution["name"]) or "FDIC institution"
        location = ", ".join(
            part
            for part in (
                string_value(institution["city"]),
                string_value(institution["state"]),
            )
            if part
        )
        return Organization(
            id=primitive_id(self.provider_id, cert if cert is not None else certificate),
            provider=self.provider_id,
            title=name,
            name=name,
            legal_name=name,
            headquarters=location or None,
            jurisdiction=string_value(institution["state_name"]),
            website=string_value(institution["website"]),
            industry="FDIC-insured depository institution",
            location=location or None,
            url=string_value(institution["record_url"]),
            identifiers=_identifiers(
                ("fdic_cert", string_value(cert)),
                ("fdic_rssd_id", string_value(institution["rssd_id"])),
                (
                    "fdic_holding_company_rssd_id",
                    string_value(institution["holding_company_rssd_id"]),
                ),
            ),
            attributes={
                **record,
                "employees": institution["employees"],
                "employees_as_of": institution["employees_as_of"],
                **{
                    key: institution[key]
                    for key in ("web_page", "website_text")
                    if institution[key]
                },
                **({"name_match": name_match} if name_match else {}),
            },
        )

    def _rows(
        self, result: HttpResult, *, context: str, needs: tuple[str, ...], offset: int = 0
    ) -> tuple[list[dict[str, JsonValue]], int, dict[str, JsonValue]]:
        """Readable rows, the publisher's total and a note when some rows were skipped.

        No rows is an empty result only when FDIC's own total agrees.
        """
        payload = as_object(result.json(), context=context)
        meta = as_dict(payload.get("meta")) or {}
        total = optional_int(meta.get("total"))
        raw_rows = as_list(payload.get("data"))
        if total is None or total < 0 or raw_rows is None:
            raise UpstreamError(
                f"{context} response has no usable total or data. The answer could not be read, "
                "so it is not evidence that nothing exists"
            )
        if not raw_rows and offset < total:
            raise UpstreamError(
                f"{context} response lists no rows but gives a total of {total}, so it is not "
                "evidence that nothing exists"
            )
        rows: list[dict[str, JsonValue]] = []
        for entry in raw_rows:
            row = as_dict(entry)
            inner = as_dict(row.get("data")) if row else None
            if inner and all(string_value(inner.get(field)) for field in needs):
                rows.append(inner)
        if raw_rows and not rows:
            raise UpstreamError(
                f"{context} rows could not be read, so this is not evidence that nothing exists"
            )
        skipped = len(raw_rows) - len(rows)
        note = f"{skipped} of {len(raw_rows)} rows could not be read and were left out."
        return rows, total, {"note": note} if skipped else {}

    async def _with_staff(self, rows: list[dict[str, JsonValue]]) -> str:
        """Add the staff of the newest quarterly report to these banks. Returns a note."""
        quarters: dict[str, list[str]] = {}
        for row in rows:
            if day := _report_day(row.get("REPDTE")):
                quarters.setdefault(day.replace("-", ""), []).append(str(row["CERT"]))
        staff: dict[str, JsonValue] = {}
        for quarter, certs in quarters.items():
            result = await self._get(
                "financials",
                {
                    "filters": f"REPDTE:{quarter} AND CERT:({' OR '.join(certs)})",
                    "fields": "CERT,REPDTE,NUMEMP",
                    "limit": len(certs),
                    "format": "json",
                },
            )
            found, _, _ = self._rows(result, context="FDIC staff", needs=("CERT",))
            staff |= {str(row["CERT"]): row.get("NUMEMP") for row in found}
        for row in rows:
            if (count := staff.get(str(row["CERT"]))) is not None:
                row["NUMEMP"] = count
        return _STAFF_NOTE

    async def _joined(
        self, options: FDICInstitutionSearchOptions, params: dict[str, str | int]
    ) -> tuple[HttpResult, list[dict[str, JsonValue]], dict[str, JsonValue]]:
        """Every bank under any spelling of the name, since the FDIC takes one at a time."""
        params = {**params, "limit": _ALL_BANKS, "offset": 0}
        names = []
        if options.name:
            names = [spellings(name, most=6) for name in (options.name, bare_name(options.name))]
        rows: dict[str, dict[str, JsonValue]] = {}
        note: dict[str, JsonValue] = {}
        for some in names or [[""]]:
            for name in some:
                search: dict[str, str | int] = {"search": f'NAME:"{name}"'} if name else {}
                result = await self._get("institutions", {**params, **search})
                found, total, said = self._rows(
                    result, context="FDIC institutions", needs=("CERT", "NAME")
                )
                if total > _ALL_BANKS:
                    raise InvalidOptions(f"{total:,} banks fit. Add a state or a name")
                rows |= {str(row["CERT"]): row for row in found}
                note |= said
            if rows:
                break
        return result, [*rows.values()], note

    async def _by_staff(
        self, options: FDICInstitutionSearchOptions, rows: list[dict[str, JsonValue]]
    ) -> tuple[list[dict[str, JsonValue]], dict[str, JsonValue]]:
        """The staff is only in the quarterly reports, so every bank that fits is joined here."""
        # Closed banks filed their last report in different quarters.
        newest = max((day for row in rows if (day := _report_day(row.get("REPDTE")))), default=None)
        if newest is None:
            return [], {}
        low, high = options.min_employees or 0, options.max_employees
        reports, _, _ = self._rows(
            await self._get(
                "financials",
                {
                    "filters": f"REPDTE:{newest.replace('-', '')} AND "
                    f"NUMEMP:[{low} TO {high if high is not None else '*'}]",
                    "fields": "CERT,REPDTE,NUMEMP",
                    "limit": _ALL_BANKS,
                    "format": "json",
                },
            ),
            context="FDIC staff",
            needs=("CERT", "NUMEMP"),
        )
        staff = {str(row["CERT"]): row for row in reports}
        fits = [{**row, **staff[str(row["CERT"])]} for row in rows if str(row["CERT"]) in staff]
        missing = sum(_report_day(row.get("REPDTE")) != newest for row in rows)
        return fits, {"banks_without_the_newest_report": missing}

    async def _search_institutions(self, options: FDICInstitutionSearchOptions) -> AdapterResult:
        filters: list[str] = []
        if options.state:
            filters.append(f'STALP:"{options.state.upper()}"')
        filters.append(f"ACTIVE:{1 if options.active else 0}")
        params: dict[str, str | int] = {
            "filters": " AND ".join(filters),
            "fields": FDIC_INSTITUTION_FIELDS,
            "limit": options.limit,
            "offset": options.offset,
            "format": "json",
            "sort_by": "CERT" if options.sort_by == "EMPLOYEES" else options.sort_by,
            "sort_order": options.sort_order,
        }
        by_staff = (
            options.sort_by == "EMPLOYEES"
            or options.min_employees is not None
            or options.max_employees is not None
        )
        staff_note, staff_read = _STAFF_NOTE, True
        if options.name or by_staff:
            result, rows, note = await self._joined(options, params)
            if by_staff:
                rows, more = await self._by_staff(options, rows)
                note |= more
            column = "NUMEMP" if options.sort_by == "EMPLOYEES" else options.sort_by
            down = options.sort_order == "DESC"
            if column == "NAME":
                rows.sort(key=lambda row: str(row["NAME"]).upper(), reverse=down)
            else:
                rows.sort(key=lambda row: number_value(row.get(column)) or 0, reverse=down)
            if options.name:
                # The FDIC also finds banks by former names, so those come last.
                asked = WantedName(options.name)
                rows.sort(key=lambda row: asked.match(str(row["NAME"])) is None)
            total = len(rows)
            rows = rows[options.offset : options.offset + options.limit]
        else:
            result = await self._get("institutions", params)
            rows, total, note = self._rows(
                result, context="FDIC institutions", needs=("CERT", "NAME"), offset=options.offset
            )
        if not by_staff:
            try:
                staff_note = await self._with_staff(rows)
            except UpstreamError as exc:
                staff_note = f"The number of employees could not be read. {exc.message}"
                staff_read = False
        institutions = [self._institution(row) for row in rows]
        if options.name:
            wanted = WantedName(options.name)
            for one in institutions:
                one["name_match"] = wanted.label(string_value(one["name"]))
        said = " ".join(str(one) for one in (note.pop("note", None), staff_note) if one)
        return AdapterResult(
            data={
                "institutions": institutions,
                "count": len(institutions),
                "total": total,
                "asset_units": "thousand_usd",
                **note,
                "note": said,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=(
                    str(options.offset + options.limit)
                    if options.offset + options.limit < total
                    else None
                ),
                total=total,
            ),
            primitives=[
                self._institution_primitive(row, None, one.get("name_match"))
                for row, one in zip(rows, institutions, strict=True)
            ],
            cache_ttl_seconds=43_200,
            partial=not staff_read,
        )

    async def _get_institution(self, options: FDICInstitutionOptions) -> AdapterResult:
        result = await self._get(
            "institutions",
            {
                "filters": f"CERT:{options.cert}",
                "fields": FDIC_INSTITUTION_FIELDS,
                "limit": 1,
                "format": "json",
            },
        )
        rows, _, _ = self._rows(result, context="FDIC institution", needs=("CERT", "NAME"))
        if not rows:
            raise ResourceNotFound(f"No FDIC institution for CERT {options.cert}")
        staff_read = True
        try:
            staff_note = await self._with_staff(rows[:1])
        except UpstreamError as exc:
            staff_note = f"The number of employees could not be read. {exc.message}"
            staff_read = False
        return AdapterResult(
            data={
                "institution": self._institution(rows[0]),
                "asset_units": "thousand_usd",
                "note": staff_note,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=[self._institution_primitive(rows[0], str(options.cert))],
            cache_ttl_seconds=43_200,
            partial=not staff_read,
        )

    async def _get_financials(self, options: FDICFinancialsOptions) -> AdapterResult:
        report_code = options.report_date.strftime("%Y%m%d")
        result = await self._get(
            "financials",
            {
                "filters": f"CERT:{options.cert} AND REPDTE:{report_code}",
                "fields": FDIC_FINANCIAL_FIELDS,
                "limit": 1,
                "format": "json",
            },
        )
        rows, _, _ = self._rows(result, context="FDIC financials", needs=("CERT",))
        if not rows:
            raise ResourceNotFound(
                "No FDIC financial record for CERT "
                f"{options.cert} on {options.report_date.isoformat()}"
            )
        row = rows[0]
        reported_code = text_value(row.get("REPDTE"))
        try:
            report_iso = (
                datetime.strptime(reported_code, "%Y%m%d").date().isoformat()
                if reported_code
                else options.report_date.isoformat()
            )
        except ValueError:
            report_iso = options.report_date.isoformat()
        financials = {
            "cert": optional_int(row.get("CERT")),
            "report_date": report_iso,
            "total_assets_thousand_usd": number_value(row.get("ASSET")),
            "deposits_thousand_usd": number_value(row.get("DEP")),
            "net_income_thousand_usd": number_value(row.get("NETINC")),
            "net_loans_and_leases_thousand_usd": number_value(row.get("LNLSNET")),
            "equity_capital_thousand_usd": number_value(row.get("EQ")),
            "employees": optional_int(row.get("NUMEMP")),
            "record_url": FDIC_INSTITUTION_URL.format(cert=options.cert),
        }
        observed_at = _iso_datetime(report_iso)
        primitives: list[Primitive] = [
            Observation(
                id=primitive_id(self.provider_id, options.cert, report_iso, metric),
                provider=self.provider_id,
                title=f"FDIC {metric.replace('_', ' ')} CERT {options.cert} {report_iso}",
                metric=metric + "_thousand_usd",
                value=amount,
                unit="thousand_usd",
                observed_at=observed_at,
                url=FDIC_INSTITUTION_URL.format(cert=options.cert),
                identifiers={"fdic_cert": str(options.cert)},
            )
            for metric in (
                "total_assets",
                "deposits",
                "net_income",
                "net_loans_and_leases",
                "equity_capital",
            )
            if (amount := number_value(financials[metric + "_thousand_usd"])) is not None
        ]
        if not primitives:
            raise UpstreamError(
                "FDIC financials response has a record but no readable amount, so it is not "
                "evidence that nothing was reported"
            )
        return AdapterResult(
            data={
                "financials": financials,
                "units": "thousand_usd",
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=43_200,
        )

    async def _search_locations(self, options: FDICLocationsOptions) -> AdapterResult:
        result = await self._get(
            "locations",
            {
                "filters": f"CERT:{options.cert}",
                "fields": FDIC_LOCATION_FIELDS,
                "limit": options.limit,
                "offset": options.offset,
                "format": "json",
            },
        )
        rows, total, note = self._rows(
            result, context="FDIC locations", needs=("CERT", "NAME"), offset=options.offset
        )
        locations = [
            {
                "office_id": text_value(row.get("ID")),
                "cert": _int_from(row.get("CERT")),
                "name": text_value(row.get("NAME")),
                "address": text_value(row.get("ADDRESS")),
                "city": text_value(row.get("CITY")),
                "state": text_value(row.get("STALP")),
                "zip": text_value(row.get("ZIP")),
                "county": text_value(row.get("COUNTY")),
                # The register flags the one office that is the institution's main office.
                "main_office": optional_int(row.get("MAINOFF")) == 1,
                # name is the bank. These are about the one office.
                "office_name": text_value(row.get("OFFNAME")),
                "office_number": optional_int(row.get("OFFNUM")),
                "service_type": text_value(row.get("SERVTYPE_DESC")),
                "office_established": _report_day(row.get("ESTYMD")),
                "office_acquired": _report_day(row.get("ACQDATE")),
                "as_of": _report_day(row.get("RUNDATE")),
            }
            for row in rows
        ]
        return AdapterResult(
            data={"locations": locations, "count": len(locations), "total": total, **note},
            primitives=[
                Place(
                    id=primitive_id(self.provider_id, "location", options.cert, office)
                    if (office := string_value(branch["office_id"]))
                    else stable_id(self.provider_id, dict(branch)),
                    provider=self.provider_id,
                    title=string_value(branch["name"]) or f"FDIC branch {options.cert}",
                    name=string_value(branch["name"]) or f"FDIC branch {options.cert}",
                    place_type="bank main office" if branch["main_office"] else "bank branch",
                    address=", ".join(
                        str(branch[k]) for k in ("address", "city", "state", "zip") if branch[k]
                    ),
                    identifiers=_identifiers(
                        ("fdic_cert", str(options.cert)), ("office_id", office)
                    ),
                    url=result.source_url(),
                    attributes={
                        key: branch[key] for key in _OFFICE_FACTS if branch[key] is not None
                    },
                )
                for branch in locations
            ],
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=(
                    str(options.offset + options.limit)
                    if options.offset + options.limit < total
                    else None
                ),
                total=total,
            ),
            cache_ttl_seconds=43_200,
        )

    async def _branch_deposits(self, options: FDICBranchDepositsOptions) -> AdapterResult:
        state = options.state.upper()
        filters = f'STALPBR:"{state}" AND YEAR:{options.year}'
        if options.cert is not None:
            filters += f" AND CERT:{options.cert}"
        result = await self._get(
            "sod",
            {
                "filters": filters,
                "fields": FDIC_BRANCH_DEPOSIT_FIELDS,
                "sort_by": "UNINUMBR",
                "sort_order": "ASC",
                "limit": options.limit,
                "offset": options.offset,
                "format": "json",
            },
        )
        payload = as_object(result.json(), context="FDIC summary of deposits")
        meta = as_dict(payload.get("meta"))
        total = optional_int(meta.get("total")) if meta else None
        raw_rows = as_list(payload.get("data"))
        if total is None or total < 0 or raw_rows is None:
            raise UpstreamError("FDIC summary of deposits response has no usable total or data")
        rows: list[dict[str, JsonValue]] = []
        for entry in raw_rows:
            wrapper = as_dict(entry)
            row = as_dict(wrapper.get("data")) if wrapper else None
            if not row:
                raise UpstreamError("FDIC summary of deposits returned an unreadable row")
            rows.append(row)
        if len(rows) > options.limit:
            raise UpstreamError("FDIC summary of deposits returned more rows than the limit")
        if not rows and options.offset < total:
            raise UpstreamError("FDIC summary of deposits returned no rows inside its own total")
        report_date = f"{options.year:04d}-06-30"
        branches: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            bank_cert = optional_int(row.get("CERT"))
            office = string_value(row.get("UNINUMBR"))
            institution = text_value(row.get("NAMEFULL"))
            if bank_cert is None or not office or not institution:
                raise UpstreamError(
                    "FDIC summary of deposits row lacks CERT, UNINUMBR or institution name"
                )
            if optional_int(row.get("YEAR")) != options.year:
                raise UpstreamError("FDIC summary of deposits row is not for the asked YEAR")
            if (text_value(row.get("STALPBR")) or "").upper() != state:
                raise UpstreamError("FDIC summary of deposits row is not in the asked state")
            if options.cert is not None and bank_cert != options.cert:
                raise UpstreamError("FDIC summary of deposits row is not for the asked CERT")
            deposits = number_value(row.get("DEPSUMBR"))
            amount = int(deposits) if deposits is not None and deposits.is_integer() else deposits
            main_flag = optional_int(row.get("BKMO"))
            main_office = main_flag == 1 if main_flag in (0, 1) else None
            branch_name = text_value(row.get("NAMEBR"))
            branch: dict[str, JsonValue] = {
                "year": options.year,
                "report_date": report_date,
                "cert": bank_cert,
                "rssd_id": string_value(row.get("RSSDID")),
                "institution_name": institution,
                "holding_company": text_value(row.get("NAMEHCR")),
                "holding_company_rssd_id": string_value(row.get("RSSDHCR")),
                "branch_unique_id": office,
                "branch_number": _int_from(row.get("BRNUM")),
                "branch_name": branch_name,
                # null when the source gives no BKMO flag; never inferred as a branch.
                "main_office": main_office,
                "service_type_code": _int_from(row.get("BRSERTYP")),
                "address": text_value(row.get("ADDRESBR")),
                "city": text_value(row.get("CITYBR")),
                "state": state,
                "zip": text_value(row.get("ZIPBR")),
                "county": text_value(row.get("CNTYNAMB")),
                "county_fips": string_value(row.get("STCNTYBR")),
                "latitude": number_value(row.get("SIMS_LATITUDE")),
                "longitude": number_value(row.get("SIMS_LONGITUDE")),
                # Whole thousands of US dollars. Absent = not reported, 0 = reported zero.
                "domestic_deposits_thousand_usd": amount,
            }
            branches.append(branch)
            attributes: dict[str, JsonValue] = {
                "institution_name": institution,
                "report_date": report_date,
                "year": options.year,
                "state": state,
                "deposits_units": "thousand_usd",
            }
            if amount is not None:
                attributes["domestic_deposits_thousand_usd"] = amount
            if main_office is not None:
                attributes["main_office"] = main_office
            address = ", ".join(
                part
                for part in (
                    string_value(branch["address"]),
                    string_value(branch["city"]),
                    state,
                    string_value(branch["zip"]),
                )
                if part
            )
            primitives.append(
                Place(
                    id=primitive_id(self.provider_id, "sod", options.year, bank_cert, office),
                    provider=self.provider_id,
                    title=branch_name or institution,
                    name=branch_name or institution,
                    place_type=(
                        None
                        if main_office is None
                        else "bank main office"
                        if main_office
                        else "bank branch"
                    ),
                    address=address or None,
                    latitude=number_value(branch["latitude"]),
                    longitude=number_value(branch["longitude"]),
                    identifiers=_identifiers(
                        ("fdic_cert", str(bank_cert)),
                        ("fdic_rssd_id", string_value(branch["rssd_id"])),
                        ("fdic_branch_unique_id", office),
                        ("fdic_branch_number", string_value(branch["branch_number"])),
                    ),
                    url=FDIC_INSTITUTION_URL.format(cert=bank_cert),
                    attributes=attributes,
                )
            )
        if len({place.id for place in primitives}) != len(primitives):
            raise UpstreamError("FDIC summary of deposits returned a repeated branch identifier")
        next_offset = options.offset + len(rows)
        complete = options.offset == 0 and len(rows) == total
        return AdapterResult(
            data={
                "state": state,
                "year": options.year,
                "report_date": report_date,
                "deposits_units": "thousand_usd",
                "sort": "UNINUMBR ASC",
                "offset": options.offset,
                "count": len(branches),
                "total": total,
                "complete": complete,
                "branches": branches,
                "coverage": (
                    f"All {total} {state} branch offices for {options.year}."
                    if complete
                    else f"Partial: {len(branches)} of {total} {state} branch offices for "
                    f"{options.year} (offset {options.offset}); not all branches."
                ),
            },
            primitives=primitives,
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(next_offset) if next_offset < total else None,
                total=total,
            ),
            cache_ttl_seconds=43_200,
        )


# --------------------------------------------------------------------------- CFPB


class CFPBComplaintSearchOptions(BaseModel, extra="forbid"):
    company: str | None = Field(default=None, min_length=2, max_length=200)
    product: str | None = Field(default=None, min_length=2, max_length=200)
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    received_from: date = Field(ge=date(2011, 12, 1))
    received_to: date = Field(ge=date(2011, 12, 1))
    sort: Literal["created_date_desc", "created_date_asc", "relevance"] = "created_date_desc"
    size: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=9_900)

    @model_validator(mode="after")
    def bounded_dates(self) -> Self:
        _check_range(self.received_from, self.received_to, max_days=366)
        return self


class CFPBAggregationOptions(BaseModel, extra="forbid"):
    dimension: Literal["product", "company", "issue", "state", "company_response"]
    company: str | None = Field(default=None, min_length=2, max_length=200)
    product: str | None = Field(default=None, min_length=2, max_length=200)
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    received_from: date = Field(ge=date(2011, 12, 1))
    received_to: date = Field(ge=date(2011, 12, 1))

    @model_validator(mode="after")
    def bounded_dates(self) -> Self:
        _check_range(self.received_from, self.received_to, max_days=366)
        return self


class CFPBAdapter(SourceAdapter):
    provider_id = "cfpb-complaints"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"complaints.search", "complaints.aggregate"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CFPB Consumer Complaint Database",
            description=(
                "Search public Consumer Financial Protection Bureau complaint metadata "
                "(no complaint narratives) and aggregate complaint counts by dimension."
            ),
            homepage="https://www.consumerfinance.gov/data-research/consumer-complaints/",
            license=(
                "CC0 public domain (CFPB Consumer Complaint Database); "
                "no complaint narratives are returned"
            ),
            attribution="Consumer Financial Protection Bureau",
            capabilities=(
                CapabilityDescriptor(
                    id="complaints.search",
                    summary="Search complaint metadata by company, product, state, and date range.",
                    input_model=CFPBComplaintSearchOptions,
                ),
                CapabilityDescriptor(
                    id="complaints.aggregate",
                    summary="Count complaints by product, company, issue, state, or response.",
                    input_model=CFPBAggregationOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "complaints.search":
            return await self._search(cast(CFPBComplaintSearchOptions, options))
        if capability_id == "complaints.aggregate":
            return await self._aggregate(cast(CFPBAggregationOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _filters(
        self,
        *,
        company: str | None,
        product: str | None,
        state: str | None,
        received_from: date,
        received_to: date,
    ) -> dict[str, str | int]:
        params: dict[str, str | int] = {
            "date_received_min": received_from.isoformat(),
            "date_received_max": received_to.isoformat(),
        }
        if company:
            params["company"] = company
        if product:
            params["product"] = product
        if state:
            params["state"] = state.upper()
        return params

    async def _get(self, params: dict[str, str | int]) -> HttpResult:
        result = await self._http.get(
            "https://www.consumerfinance.gov/data-research/consumer-complaints/search/api/v1/",
            allowed_hosts=CFPB_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        return result

    def _complaint(self, record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        complaint_id = string_value(record.get("complaint_id"))
        tags = as_list(record.get("tags")) or []
        return {
            "complaint_id": complaint_id,
            "received_at": text_value(record.get("date_received")),
            "sent_to_company_at": text_value(record.get("date_sent_to_company")),
            "company": text_value(record.get("company")),
            "product": text_value(record.get("product")),
            "sub_product": text_value(record.get("sub_product")),
            "issue": text_value(record.get("issue")),
            "sub_issue": text_value(record.get("sub_issue")),
            "state": text_value(record.get("state")),
            "zip_code": text_value(record.get("zip_code")),
            "tags": [tag for tag in (text_value(entry) for entry in tags) if tag],
            "submitted_via": text_value(record.get("submitted_via")),
            "company_response": text_value(record.get("company_response")),
            "company_public_response": text_value(record.get("company_public_response")),
            "timely": text_value(record.get("timely")),
            "record_url": CFPB_COMPLAINT_URL.format(id=complaint_id) if complaint_id else None,
        }

    def _complaint_primitive(self, complaint: dict[str, JsonValue]) -> Document:
        complaint_id = string_value(complaint["complaint_id"]) or "unknown"
        company = string_value(complaint["company"]) or "unknown company"
        product = string_value(complaint["product"]) or "consumer financial product"
        issue = string_value(complaint["issue"])
        sub_issue = string_value(complaint["sub_issue"])
        summary = " — ".join(part for part in (issue, sub_issue) if part) or None
        return Document(
            id=primitive_id(self.provider_id, complaint_id),
            provider=self.provider_id,
            title=f"CFPB complaint {complaint_id} against {company}",
            summary=summary,
            url=string_value(complaint["record_url"]),
            document_type="consumer_complaint_metadata",
            published_at=_iso_datetime(complaint["received_at"]),
            identifiers={"cfpb_complaint_id": complaint_id},
            labels=[label for label in (product, string_value(complaint["issue"])) if label],
            attributes=dict(complaint),
        )

    async def _search(self, options: CFPBComplaintSearchOptions) -> AdapterResult:
        params = self._filters(
            company=options.company,
            product=options.product,
            state=options.state,
            received_from=options.received_from,
            received_to=options.received_to,
        )
        params.update(
            {
                "size": options.size,
                "frm": options.offset,
                "sort": options.sort,
                "no_aggs": "true",
            }
        )
        result = await self._get(params)
        payload = as_object(result.json(), context="CFPB complaint search")
        hits = as_object(payload.get("hits"), context="CFPB search hits")
        total_block = as_dict(hits.get("total")) or {}
        total = optional_int(total_block.get("value")) or 0
        complaints: list[dict[str, JsonValue]] = []
        for entry in as_list(hits.get("hits")) or []:
            hit = as_dict(entry)
            source = as_dict(hit.get("_source")) if hit else None
            if source:
                complaints.append(self._complaint(source))
        next_offset = options.offset + options.size
        return AdapterResult(
            data={
                "complaints": complaints,
                "count": len(complaints),
                "total": total,
                "date_range": {
                    "received_from": options.received_from.isoformat(),
                    "received_to": options.received_to.isoformat(),
                },
                "narratives_included": False,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(next_cursor=str(next_offset) if next_offset < total else None, total=total),
            primitives=[self._complaint_primitive(row) for row in complaints],
            cache_ttl_seconds=21_600,
        )

    async def _aggregate(self, options: CFPBAggregationOptions) -> AdapterResult:
        params = self._filters(
            company=options.company,
            product=options.product,
            state=options.state,
            received_from=options.received_from,
            received_to=options.received_to,
        )
        params.update({"size": 0, "no_aggs": "false"})
        result = await self._get(params)
        payload = as_object(result.json(), context="CFPB complaint aggregation")
        hits = as_object(payload.get("hits"), context="CFPB search hits")
        total_block = as_dict(hits.get("total")) or {}
        total = optional_int(total_block.get("value")) or 0
        aggregations = as_dict(payload.get("aggregations")) or {}
        dimension_block = as_dict(aggregations.get(options.dimension)) or {}
        nested = as_dict(dimension_block.get(options.dimension)) or {}
        buckets: list[dict[str, JsonValue]] = []
        for entry in as_list(nested.get("buckets")) or []:
            bucket = as_dict(entry)
            if not bucket:
                continue
            buckets.append(
                {
                    "key": text_value(bucket.get("key")),
                    "count": optional_int(bucket.get("doc_count")) or 0,
                }
            )
        return AdapterResult(
            data={
                "dimension": options.dimension,
                "buckets": buckets,
                "count": len(buckets),
                "total": total,
                "date_range": {
                    "received_from": options.received_from.isoformat(),
                    "received_to": options.received_to.isoformat(),
                },
                "narratives_included": False,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=[
                Observation(
                    id=stable_id(
                        self.provider_id,
                        {"filters": options.model_dump(mode="json"), "key": bucket["key"]},
                    ),
                    provider=self.provider_id,
                    title=str(bucket["key"]),
                    metric="complaints",
                    value=bucket["count"],
                    unit="complaints",
                    dimensions={
                        **options.model_dump(mode="json", exclude_none=True),
                        options.dimension: bucket["key"],
                    },
                    url=result.source_url(),
                )
                for bucket in buckets
            ],
            cache_ttl_seconds=21_600,
        )


# ----------------------------------------------------------------------- Treasury


class _TreasuryRange(BaseModel, extra="forbid"):
    start_date: date = Field(ge=date(1990, 1, 1))
    end_date: date = Field(ge=date(1990, 1, 1))
    page_size: int = Field(default=100, ge=1, le=1_000)
    page_number: int = Field(default=1, ge=1, le=1_000)

    @model_validator(mode="after")
    def bounded_dates(self) -> Self:
        _check_range(self.start_date, self.end_date, max_days=3_660)
        return self


class TreasuryDebtOptions(_TreasuryRange):
    sort: Literal["record_date", "-record_date"] = "record_date"


class TreasuryInterestRateOptions(_TreasuryRange):
    pass


class TreasuryExchangeRateOptions(_TreasuryRange):
    country: str | None = Field(default=None, min_length=2, max_length=100, pattern=r"^[^,:]+$")
    currency: str | None = Field(default=None, min_length=2, max_length=100, pattern=r"^[^,:]+$")


class TreasuryFiscalDataAdapter(SourceAdapter):
    provider_id = "treasury-fiscaldata"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "debt_to_penny.series",
            "avg_interest_rates.series",
            "rates_of_exchange.series",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="U.S. Treasury Fiscal Data",
            description=(
                "Read official Treasury series: public debt outstanding, average interest "
                "rates on Treasury securities, and Treasury reporting rates of exchange."
            ),
            homepage="https://fiscaldata.treasury.gov",
            license=(
                "U.S. Department of the Treasury open data: free to copy, adapt, and "
                "redistribute for commercial or non-commercial use without restriction"
            ),
            attribution="Bureau of the Fiscal Service, U.S. Department of the Treasury",
            capabilities=(
                CapabilityDescriptor(
                    id="debt_to_penny.series",
                    summary="Daily total public debt outstanding over a bounded date range.",
                    input_model=TreasuryDebtOptions,
                ),
                CapabilityDescriptor(
                    id="avg_interest_rates.series",
                    summary="Average interest rates by Treasury security type and month.",
                    input_model=TreasuryInterestRateOptions,
                ),
                CapabilityDescriptor(
                    id="rates_of_exchange.series",
                    summary="Quarterly Treasury reporting rates of exchange by country.",
                    input_model=TreasuryExchangeRateOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "debt_to_penny.series":
            return await self._debt(cast(TreasuryDebtOptions, options))
        if capability_id == "avg_interest_rates.series":
            return await self._interest_rates(cast(TreasuryInterestRateOptions, options))
        if capability_id == "rates_of_exchange.series":
            return await self._exchange_rates(cast(TreasuryExchangeRateOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _fetch(
        self,
        endpoint: str,
        *,
        options: _TreasuryRange,
        extra_filters: list[str] | None = None,
        sort: str = "record_date",
        fields: str,
    ) -> HttpResult:
        filters = [
            f"record_date:gte:{options.start_date.isoformat()}",
            f"record_date:lte:{options.end_date.isoformat()}",
            *(extra_filters or []),
        ]
        result = await self._http.get(
            f"https://api.fiscaldata.treasury.gov/services/api/fiscal_service/{endpoint}",
            allowed_hosts=TREASURY_HOSTS,
            params={
                "fields": fields,
                "filter": ",".join(filters),
                "sort": sort,
                "page[size]": options.page_size,
                "page[number]": options.page_number,
            },
        )
        ensure_success(result, provider=self.provider_id)
        return result

    def _page(self, *, rows: int, options: _TreasuryRange, total: int) -> Page:
        has_next = options.page_number * options.page_size < total
        return Page(
            next_cursor=str(options.page_number + 1) if has_next else None,
            total=total or rows,
        )

    def _rows(
        self, payload: dict[str, JsonValue], options: _TreasuryRange
    ) -> tuple[list[dict[str, JsonValue]], int, dict[str, JsonValue]]:
        """The rows of this page, the publisher's total and a note when some rows were skipped."""
        meta = as_dict(payload.get("meta")) or {}
        total = optional_int(meta.get("total-count"))
        if total is None:
            total = optional_int(meta.get("count"))
        rows = listed(
            payload.get("data"),
            context="Treasury Fiscal Data",
            total=total,
            start=(options.page_number - 1) * options.page_size,
        )
        kept = [row for entry in rows if (row := as_dict(entry)) and row.get("record_date")]
        note = unread_note(len(rows) - len(kept), len(rows), context="Treasury Fiscal Data")
        return kept, total or 0, note

    async def _debt(self, options: TreasuryDebtOptions) -> AdapterResult:
        result = await self._fetch(
            "v2/accounting/od/debt_to_penny",
            options=options,
            sort=options.sort,
            fields=("record_date,debt_held_public_amt,intragov_hold_amt,tot_pub_debt_out_amt"),
        )
        payload = as_object(result.json(), context="Treasury debt response")
        rows, total, note = self._rows(payload, options)
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for row in rows:
            record_date = text_value(row.get("record_date"))
            record: dict[str, JsonValue] = {
                "record_date": record_date,
                "debt_held_by_public_usd": number_value(row.get("debt_held_public_amt")),
                "intragovernmental_holdings_usd": number_value(row.get("intragov_hold_amt")),
                "total_public_debt_outstanding_usd": number_value(row.get("tot_pub_debt_out_amt")),
            }
            records.append(record)
            primitives.append(
                Observation(
                    id=primitive_id(self.provider_id, "debt_to_penny", record_date),
                    provider=self.provider_id,
                    title=f"U.S. total public debt outstanding {record_date}",
                    metric="total_public_debt_outstanding_usd",
                    value=record["total_public_debt_outstanding_usd"],
                    unit="USD",
                    observed_at=_iso_datetime(record_date),
                    attributes=dict(row),
                )
            )
        count = len(records)
        return AdapterResult(
            data={
                "dataset": "debt_to_penny",
                "records": records,
                "count": count,
                "total": total,
                "currency": "USD",
                **note,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=self._page(rows=count, options=options, total=total),
            primitives=primitives,
            cache_ttl_seconds=21_600,
        )

    async def _interest_rates(self, options: TreasuryInterestRateOptions) -> AdapterResult:
        result = await self._fetch(
            "v2/accounting/od/avg_interest_rates",
            options=options,
            fields="record_date,security_type_desc,security_desc,avg_interest_rate_amt",
        )
        payload = as_object(result.json(), context="Treasury interest rate response")
        rows, total, note = self._rows(payload, options)
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for row in rows:
            record_date = text_value(row.get("record_date"))
            security = text_value(row.get("security_desc"))
            rate = number_value(row.get("avg_interest_rate_amt"))
            records.append(
                {
                    "record_date": record_date,
                    "security_type": text_value(row.get("security_type_desc")),
                    "security_description": security,
                    "average_interest_rate_percent": rate,
                }
            )
            primitives.append(
                Observation(
                    id=primitive_id(self.provider_id, "avg_interest_rates", record_date, security),
                    provider=self.provider_id,
                    title=f"Average interest rate, {security} ({record_date})",
                    metric="average_interest_rate_percent",
                    value=rate,
                    unit="percent",
                    observed_at=_iso_datetime(record_date),
                    dimensions={"security_description": security},
                    attributes=dict(row),
                )
            )
        count = len(records)
        return AdapterResult(
            data={
                "dataset": "avg_interest_rates",
                "records": records,
                "count": count,
                "total": total,
                "rate_unit": "percent",
                **note,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=self._page(rows=count, options=options, total=total),
            primitives=primitives,
            cache_ttl_seconds=21_600,
        )

    async def _exchange_rates(self, options: TreasuryExchangeRateOptions) -> AdapterResult:
        extra_filters: list[str] = []
        if options.country:
            extra_filters.append(f"country:eq:{options.country}")
        if options.currency:
            extra_filters.append(f"currency:eq:{options.currency}")
        result = await self._fetch(
            "v1/accounting/od/rates_of_exchange",
            options=options,
            extra_filters=extra_filters,
            fields=(
                "record_date,effective_date,country,currency,country_currency_desc,exchange_rate"
            ),
        )
        payload = as_object(result.json(), context="Treasury exchange rate response")
        rows, total, note = self._rows(payload, options)
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for row in rows:
            record_date = text_value(row.get("record_date"))
            currency = text_value(row.get("currency"))
            rate = number_value(row.get("exchange_rate"))
            records.append(
                {
                    "record_date": record_date,
                    "effective_date": text_value(row.get("effective_date")),
                    "country": text_value(row.get("country")),
                    "currency": currency,
                    "country_currency_desc": text_value(row.get("country_currency_desc")),
                    "exchange_rate": rate,
                }
            )
            primitives.append(
                Observation(
                    id=primitive_id(
                        self.provider_id,
                        "rates_of_exchange",
                        record_date,
                        string_value(row.get("country_currency_desc")),
                    ),
                    provider=self.provider_id,
                    title=(
                        "Treasury reporting rate of exchange "
                        f"{row.get('country_currency_desc')} {record_date}"
                    ),
                    metric="exchange_rate",
                    value=rate,
                    unit="foreign currency units per U.S. dollar",
                    observed_at=_iso_datetime(record_date),
                    dimensions={"country": string_value(row.get("country")), "currency": currency},
                    attributes=dict(row),
                )
            )
        count = len(records)
        return AdapterResult(
            data={
                "dataset": "rates_of_exchange",
                "records": records,
                "count": count,
                "total": total,
                "rate_unit": "foreign currency units per U.S. dollar",
                **note,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=self._page(rows=count, options=options, total=total),
            primitives=primitives,
            cache_ttl_seconds=21_600,
        )


# -------------------------------------------------------------------- Frankfurter


class FrankfurterRangeOptions(BaseModel, extra="forbid"):
    start_date: date = Field(ge=date(1999, 1, 4))
    end_date: date = Field(ge=date(1999, 1, 4))
    base: str = Field(default="USD", pattern=r"^[A-Za-z]{3}$")
    symbols: list[str] = Field(default_factory=list, max_length=15)

    @model_validator(mode="after")
    def bounded_dates(self) -> Self:
        _check_range(self.start_date, self.end_date, max_days=366)
        for symbol in self.symbols:
            if not symbol.isalpha() or len(symbol) != 3:
                raise ValueError("symbols must be three-letter ISO 4217 currency codes")
        return self


class FrankfurterLatestOptions(BaseModel, extra="forbid"):
    base: str = Field(default="USD", pattern=r"^[A-Za-z]{3}$")
    symbols: list[str] = Field(default_factory=list, max_length=15)

    @model_validator(mode="after")
    def valid_symbols(self) -> Self:
        for symbol in self.symbols:
            if not symbol.isalpha() or len(symbol) != 3:
                raise ValueError("symbols must be three-letter ISO 4217 currency codes")
        return self


class FrankfurterAdapter(SourceAdapter):
    provider_id = "frankfurter"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"rates.range", "rates.latest", "currencies.list"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Frankfurter exchange rates",
            description=(
                "Daily reference exchange rates from the Frankfurter API, sourced from "
                "official central banks; dated ranges and latest quotes."
            ),
            homepage="https://frankfurter.dev",
            license=(
                "Frankfurter is open source (MIT); rates come from official central-bank "
                "sources published on frankfurter.dev/providers"
            ),
            attribution="Frankfurter (frankfurter.dev); ECB and other official sources",
            capabilities=(
                CapabilityDescriptor(
                    id="rates.range",
                    summary="Daily reference rates for a bounded date range and currency set.",
                    input_model=FrankfurterRangeOptions,
                ),
                CapabilityDescriptor(
                    id="rates.latest",
                    summary="Latest published reference rates for a base currency.",
                    input_model=FrankfurterLatestOptions,
                ),
                CapabilityDescriptor(
                    id="currencies.list",
                    summary="List currencies supported by Frankfurter.",
                    input_model=EmptyCurrenciesOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "rates.range":
            return await self._range(cast(FrankfurterRangeOptions, options))
        if capability_id == "rates.latest":
            return await self._latest(cast(FrankfurterLatestOptions, options))
        if capability_id == "currencies.list":
            return await self._currencies()
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get(self, path: str, params: dict[str, str | int] | None = None) -> HttpResult:
        result = await self._http.get(
            f"https://api.frankfurter.dev/v1{path}",
            allowed_hosts=FRANKFURTER_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        return result

    def _observations(
        self, rates: dict[str, JsonValue], *, base: str
    ) -> tuple[list[JsonValue], list[Primitive]]:
        observations: list[JsonValue] = []
        primitives: list[Primitive] = []
        for day in sorted(rates):
            quotes = as_dict(rates[day]) or {}
            for currency in sorted(quotes):
                rate = number_value(quotes[currency])
                if rate is None:
                    continue
                observations.append({"date": day, "currency": currency, "rate": rate})
                primitives.append(
                    Observation(
                        id=primitive_id(self.provider_id, base, currency, day),
                        provider=self.provider_id,
                        title=f"{base}/{currency} reference rate {day}",
                        metric=f"fx_rate:{base}/{currency}",
                        value=rate,
                        unit=f"{currency} per 1 {base}",
                        observed_at=_iso_datetime(day),
                        dimensions={"base": base, "quote": currency},
                    )
                )
        return observations, primitives

    async def _range(self, options: FrankfurterRangeOptions) -> AdapterResult:
        params: dict[str, str | int] = {"base": options.base.upper()}
        if options.symbols:
            params["symbols"] = ",".join(symbol.upper() for symbol in options.symbols)
        result = await self._get(
            f"/{options.start_date.isoformat()}..{options.end_date.isoformat()}", params
        )
        payload = as_object(result.json(), context="Frankfurter rates response")
        base = text_value(payload.get("base")) or options.base.upper()
        rates = as_object(payload.get("rates"), context="Frankfurter rates")
        observations, primitives = self._observations(rates, base=base)
        return AdapterResult(
            data={
                "base": base,
                "start_date": text_value(payload.get("start_date"))
                or options.start_date.isoformat(),
                "end_date": text_value(payload.get("end_date")) or options.end_date.isoformat(),
                "observations": observations,
                "count": len(observations),
                "rate_unit": f"quote currency units per 1 {base}",
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=3_600,
        )

    async def _latest(self, options: FrankfurterLatestOptions) -> AdapterResult:
        params: dict[str, str | int] = {"base": options.base.upper()}
        if options.symbols:
            params["symbols"] = ",".join(symbol.upper() for symbol in options.symbols)
        result = await self._get("/latest", params)
        payload = as_object(result.json(), context="Frankfurter latest response")
        base = text_value(payload.get("base")) or options.base.upper()
        rates = as_object(payload.get("rates"), context="Frankfurter rates")
        if not (day := text_value(payload.get("date"))):
            raise UpstreamError("Frankfurter gave rates without their date")
        observations, primitives = self._observations({day: rates}, base=base)
        return AdapterResult(
            data={
                "base": base,
                "date": day,
                "observations": observations,
                "count": len(observations),
                "rate_unit": f"quote currency units per 1 {base}",
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=1_800,
        )

    async def _currencies(self) -> AdapterResult:
        result = await self._get("/currencies")
        payload = as_object(result.json(), context="Frankfurter currencies response")
        currencies: dict[str, str] = {}
        for code, name in payload.items():
            label = text_value(name)
            if label and re.fullmatch(r"[A-Z]{3}", code):
                currencies[code] = label
        if not currencies:
            raise UpstreamError("The answer of Frankfurter is not a list of currencies")
        return AdapterResult(
            data={"currencies": currencies, "count": len(currencies)},
            primitives=[
                Entity(
                    id=primitive_id(self.provider_id, "currency", code),
                    provider=self.provider_id,
                    title=f"{code} — {name}",
                    name=name,
                    entity_type="currency",
                    identifiers={"currency": code},
                    url=result.source_url(),
                )
                for code, name in currencies.items()
            ],
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            cache_ttl_seconds=86_400,
        )


# ---------------------------------------------------------------------------- BLS


class BLSSeriesOptions(BaseModel, extra="forbid"):
    series_ids: list[str] = Field(min_length=1, max_length=10)
    start_year: int = Field(ge=2000, le=2100)
    end_year: int = Field(ge=2000, le=2100)

    @model_validator(mode="after")
    def bounded_series(self) -> Self:
        for series_id in self.series_ids:
            if not series_id.isupper() or not series_id.isalnum() or len(series_id) > 25:
                raise ValueError("series ids must be uppercase BLS series identifiers")
        if self.end_year < self.start_year:
            raise ValueError("end_year must not precede start_year")
        if self.end_year - self.start_year > 9:
            raise ValueError("the BLS public API v1 allows at most 10 years per request")
        return self


class _DailyQuota(UpstreamRateLimited):
    """The daily allocation cannot be restored by repeating a request."""

    retryable = False


class BLSAdapter(SourceAdapter):
    provider_id = "bls"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"series.observations"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="U.S. Bureau of Labor Statistics",
            description=(
                "Fetch BLS time series (CPI, unemployment, payrolls, and other series) "
                "from the keyless public API v1: up to 10 series and 10 years per request, "
                "25 queries per day per IP."
            ),
            homepage="https://www.bls.gov/developers/",
            license=(
                "U.S. federal government public data, in the public domain; BLS asks for "
                "attribution of the Bureau of Labor Statistics as the source"
            ),
            attribution="U.S. Bureau of Labor Statistics",
            capabilities=(
                CapabilityDescriptor(
                    id="series.observations",
                    summary=(
                        "US civilian unemployment, payrolls and CPI. "
                        "Fetch up to 10 BLS series over up to 10 years."
                    ),
                    input_model=BLSSeriesOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "series.observations":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        series_options = cast(BLSSeriesOptions, options)
        result = await self._http.post_json(
            "https://api.bls.gov/publicAPI/v1/timeseries/data/",
            allowed_hosts=BLS_HOSTS,
            json_body={
                "seriesid": list(series_options.series_ids),
                "startyear": str(series_options.start_year),
                "endyear": str(series_options.end_year),
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="BLS response")
        status = text_value(payload.get("status"))
        messages = [
            message
            for message in (text_value(entry) for entry in (as_list(payload.get("message")) or []))
            if message
        ]
        if status != "REQUEST_SUCCEEDED":
            if any("daily threshold" in message.casefold() for message in messages):
                raise _DailyQuota(
                    "BLS reported that the daily query allocation was exhausted. "
                    "Wait for the next allocation before requesting more data.",
                    upstream_status=result.status_code,
                )
            raise UpstreamError(
                "BLS did not process the request"
                + (f": {'; '.join(messages)}" if messages else ""),
                upstream_status=result.status_code,
            )
        results = as_object(payload.get("Results"), context="BLS results")
        series_rows = as_list(results.get("series")) or []
        series: list[JsonValue] = []
        primitives: list[Primitive] = []
        total_observations = 0
        for entry in series_rows:
            row = as_dict(entry)
            if not row:
                continue
            series_id = text_value(row.get("seriesID")) or ""
            observations: list[JsonValue] = []
            for point in as_list(row.get("data")) or []:
                observation = as_dict(point)
                if not observation:
                    continue
                year = text_value(observation.get("year"))
                period = text_value(observation.get("periodName"))
                value = number_value(observation.get("value"))
                observations.append(
                    {
                        "year": year,
                        "period": text_value(observation.get("period")),
                        "period_name": period,
                        "value": value,
                    }
                )
                if value is not None and year:
                    primitives.append(
                        Observation(
                            id=primitive_id(
                                self.provider_id,
                                series_id,
                                year,
                                string_value(observation.get("period")),
                            ),
                            provider=self.provider_id,
                            title=f"BLS {series_id} {period} {year}",
                            metric=series_id,
                            value=value,
                            unit="as published by BLS for this series",
                            observed_at=_bls_observed_at(
                                year, string_value(observation.get("period"))
                            ),
                            dimensions={
                                "period": string_value(observation.get("period")),
                                "period_name": period,
                            },
                            identifiers={"bls_series_id": series_id},
                        )
                    )
            total_observations += len(observations)
            series.append(
                {"series_id": series_id, "observations": observations, "count": len(observations)}
            )
        if total_observations == 0:
            raise UpstreamError(
                "BLS returned no observations"
                + (f": {'; '.join(messages)}" if messages else " for the requested series"),
                upstream_status=result.status_code,
            )
        return AdapterResult(
            data={
                "series": series,
                "count": len(series),
                "total_observations": total_observations,
                "years": {"start": series_options.start_year, "end": series_options.end_year},
                "units": "as published by BLS for each series",
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=43_200,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        BLSAdapter(http),
        CFPBAdapter(http),
        FDICAdapter(http),
        FrankfurterAdapter(http),
        TreasuryFiscalDataAdapter(http),
    ]
