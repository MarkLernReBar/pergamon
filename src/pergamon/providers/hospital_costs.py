"""Find US hospital facilities by reported bed count in CMS Hospital Provider Cost Report Data.

Each record is one hospital cost report from one dated annual release, not a statement
about beds today. The adapter pins a release to its own dataset id so a later CMS
release cannot silently change the answer.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Literal, NamedTuple
from urllib.parse import urlencode

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Organization, Primitive
from pergamon.providers.access_agreements import AccessAgreementList, AccessAgreements
from pergamon.providers.base import SourceAdapter
from pergamon.providers.state_option import State

_HOST = "data.cms.gov"
_API = f"https://{_HOST}/data-api/v1/dataset"
_LANDING = f"https://{_HOST}/provider-compliance/cost-reports/hospital-provider-cost-report"
_DICTIONARY = (
    f"https://{_HOST}/sites/default/files/2024-03/9756088d-5280-4090-80b9-449d31ef25a3/"
    "Cost%20Report%20Data%20Dictionary%20Update.pdf"
)

BedMeasure = Literal["total", "hospital", "adults_peds"]
# Column, worksheet location and wording come from the CMS data dictionary.
_BEDS: dict[BedMeasure, tuple[str, str]] = {
    "total": ("Number of Beds + Total for all Subproviders", "Worksheet S-3 Part I line 27"),
    "hospital": ("Number of Beds", "Worksheet S-3 Part I line 14"),
    "adults_peds": ("Hospital Number of Beds For Adults & Peds", "Worksheet S-3 Part I line 1"),
}
_BED_DEFINITION = (
    "Beds available for use by patients at the end of the cost reporting period: adult, "
    "pediatric, birthing room or newborn ICU beds (not bassinets) kept in a patient care area "
    "for lodging patients. Self-reported by the hospital on its Medicare cost report."
)
_COLUMNS = (
    "rpt_rec_num,Provider CCN,Hospital Name,Street Address,City,State Code,Zip Code,County,"
    "CCN Facility Type,Provider Type,Type of Control,Rural Versus Urban,"
    "Fiscal Year Begin Date,Fiscal Year End Date,"
    + ",".join(column for column, _ in _BEDS.values())
)


class _Release(NamedTuple):
    dataset_id: str
    title: str


# Release years are federal fiscal years: every report in the "2024" release begins between
# 2023-10-01 and 2024-09-30 (observed; checked again on every response).
_RELEASES: dict[int, _Release] = {
    2021: _Release(
        "98b7383e-ad67-44d5-a7d8-0a80a92a72c1", "Hospital Provider Cost Report : 2021-12-05"
    ),
    2022: _Release(
        "8457c184-a531-40db-8597-2497fec80c7a", "Hospital Provider Cost Report : 2022-12-06"
    ),
    2023: _Release(
        "f08d4c46-c0e4-4bcb-a54a-c62c87d59251", "Hospital Provider Cost Report : 2023-12-06"
    ),
    2024: _Release(
        "bcddce31-68ff-4475-9024-77f6eb3a1e96", "Hospital Provider Cost Report : 2024-01-02"
    ),
}


def _name_words(text: str) -> list[str]:
    """CMS looks for these letters anywhere in the name, which it prints in capitals."""
    return [word for word in re.findall(r"[A-Z0-9]+", text.upper()) if len(word) > 2]


class HospitalSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: State
    name: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description="Words in the hospital name, such as Sinai-Grace.",
    )
    min_beds: int | None = Field(default=None, ge=1)
    bed_measure: BedMeasure = Field(
        default="hospital",
        description=(
            "hospital counts the beds of the hospital itself (line 14). total adds the nursing "
            "home, psychiatric and rehabilitation units that report with it (line 27). adults_peds "
            "is line 1."
        ),
    )
    report_year: Literal[2021, 2022, 2023, 2024] = Field(
        default=2024, description="Release year (federal fiscal year of the cost reports)"
    )
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)

    @field_validator("name")
    @classmethod
    def _has_words(cls, value: str | None) -> str | None:
        if value is not None and not _name_words(value):
            raise ValueError("The name needs a word of three letters or more")
        return value


class _Stats(BaseModel, strict=True):
    found_rows: int = Field(ge=0)
    total_rows: int = Field(ge=0)


class _Report(BaseModel, strict=True, populate_by_name=True, str_strip_whitespace=True):
    report_id: str = Field(alias="rpt_rec_num", pattern=r"^[0-9]{1,12}$")
    ccn: str = Field(alias="Provider CCN", pattern=r"^[0-9A-Z]{6}$")
    name: str = Field(alias="Hospital Name", min_length=1)
    street: str = Field(alias="Street Address")
    city: str = Field(alias="City")
    state: str = Field(alias="State Code", pattern=r"^[A-Z]{2}$")
    zip_code: str = Field(alias="Zip Code")
    county: str = Field(alias="County")
    facility_type: str = Field(alias="CCN Facility Type")
    provider_type: str = Field(alias="Provider Type")
    control_code: str = Field(alias="Type of Control")
    rural_urban: str = Field(alias="Rural Versus Urban")
    fy_begin: str = Field(alias="Fiscal Year Begin Date", pattern=r"^\d{4}-\d{2}-\d{2}$")
    fy_end: str = Field(alias="Fiscal Year End Date", pattern=r"^\d{4}-\d{2}-\d{2}$")
    beds_total: str = Field(alias=_BEDS["total"][0], pattern=r"^[0-9]{0,6}$")
    beds_hospital: str = Field(alias=_BEDS["hospital"][0], pattern=r"^[0-9]{0,6}$")
    beds_adults_peds: str = Field(alias=_BEDS["adults_peds"][0], pattern=r"^[0-9]{0,6}$")


def _int_or_none(value: str) -> int | None:
    return int(value) if value else None


def _text_or_none(value: str) -> str | None:
    return value or None


def _filter_params(options: HospitalSearch) -> dict[str, str]:
    conditions = [("State Code", "=", options.state)]
    if options.name:
        conditions += [("Hospital Name", "CONTAINS", word) for word in _name_words(options.name)]
    if options.min_beds is not None:
        column = _BEDS[options.bed_measure][0]
        # The upstream treats an empty bed value as passing ">=", so exclude it explicitly.
        conditions += [(column, ">=", str(options.min_beds)), (column, "<>", "")]
    params: dict[str, str] = {}
    for index, (path, operator, value) in enumerate(conditions):
        prefix = f"filter[c{index}][condition]"
        params |= {
            f"{prefix}[path]": path,
            f"{prefix}[operator]": operator,
            f"{prefix}[value]": value,
        }
    return params


def _record_url(dataset_id: str, report_id: str) -> str:
    query = urlencode(
        {
            "filter[r][condition][path]": "rpt_rec_num",
            "filter[r][condition][operator]": "=",
            "filter[r][condition][value]": report_id,
        }
    )
    return f"{_API}/{dataset_id}/data?{query}"


class CMSHospitalsAdapter(SourceAdapter):
    provider_id = "cms-hospitals"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._agreements = AccessAgreementList(http)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"hospitals.search", "access_agreements.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Hospital Provider Cost Report",
            description=(
                "US hospital facilities from Medicare cost reports with name, address, CMS "
                "Certification Number and the beds the hospital reported at the end of its "
                "cost reporting period. Choose an annual release and check its dates. Also the "
                "Justice Department's agreements with hospitals and clinics over access for "
                "patients, such as interpreters."
            ),
            homepage=_LANDING,
            license="U.S. Government public data; data.cms.gov terms apply",
            attribution="Centers for Medicare & Medicaid Services (CMS), Hospital Cost Report",
            capabilities=(
                CapabilityDescriptor(
                    id="hospitals.search",
                    summary=(
                        "How many beds does a hospital have? Find hospitals by US state, name and "
                        "minimum reported bed count, with address, CMS number and report dates."
                    ),
                    input_model=HospitalSearch,
                ),
                CapabilityDescriptor(
                    id="access_agreements.search",
                    summary=(
                        "Did this hospital or clinic settle with the Justice Department over sign "
                        "language interpreters, HIV or access for disabled patients? Agreements "
                        "from 2011 to 2022, with terms and amounts."
                    ),
                    input_model=AccessAgreements,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "hospitals.search" and isinstance(options, HospitalSearch):
            try:
                return await self._search(options)
            except ValueError as exc:
                raise UpstreamError("Invalid CMS hospital cost report response") from exc
        if isinstance(options, AccessAgreements):
            return await self._agreements.search(options)
        raise UpstreamError(f"Unsupported CMS hospital request: {capability_id}")

    async def _search(self, options: HospitalSearch) -> AdapterResult:
        release = _RELEASES[options.report_year]
        base = f"{_API}/{release.dataset_id}/data"
        filters = _filter_params(options)
        stats = await self._http.get(f"{base}/stats", allowed_hosts=(_HOST,), params=filters)
        ensure_success(stats, provider=self.provider_id)
        found = _Stats.model_validate(stats.json()).found_rows
        sort = (
            "-" + _BEDS[options.bed_measure][0] if options.min_beds is not None else "Provider CCN"
        )
        result = await self._http.get(
            base,
            allowed_hosts=(_HOST,),
            params={
                **filters,
                "column": _COLUMNS,
                # The same facility and the same bed count can each span multiple pages.
                "sort": f"{sort},rpt_rec_num",
                "size": options.limit,
                "offset": options.offset,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if not isinstance(payload, list):
            raise UpstreamError("CMS hospital cost report data was not a list")
        reports = [_Report.model_validate(item) for item in payload]
        self._check(options, found, reports)
        records = [self._record(options, release, report) for report in reports]
        end = options.offset + len(records)
        window = (f"{options.report_year - 1}-10-01", f"{options.report_year}-09-30")
        return AdapterResult(
            data={
                "state": options.state,
                "report_year": options.report_year,
                "release": release.title,
                "fiscal_year_begins_between": list(window),
                "bed_measure": options.bed_measure,
                "bed_source": _BEDS[options.bed_measure][1],
                "bed_definition": _BED_DEFINITION,
                "min_beds": options.min_beds,
                "records": records,
                "count": len(records),
                "total": found,
                "offset": options.offset,
                "limitations": self._limitations(options),
                "data_dictionary": _DICTIONARY,
            },
            source_urls=[result.source_url(), stats.source_url()],
            upstream_status=result.status_code,
            page=Page(next_cursor=str(end) if end < found else None, total=found),
            primitives=[self._organization(r) for r in records],
        )

    def _check(self, options: HospitalSearch, found: int, reports: list[_Report]) -> None:
        end = options.offset + len(reports)
        if len(reports) > options.limit or (reports and end > found):
            raise UpstreamError("CMS returned more cost reports than the request or count allows")
        if len(reports) < options.limit and end < found:
            raise UpstreamError("CMS returned a short page before the end of the matching reports")
        first, last = f"{options.report_year - 1}-10-01", f"{options.report_year}-09-30"
        previous: tuple[int, str, int] | None = None
        seen: set[str] = set()
        for report in reports:
            begin, finish = date.fromisoformat(report.fy_begin), date.fromisoformat(report.fy_end)
            if report.state != options.state:
                raise UpstreamError(f"CMS returned a report outside state {options.state}")
            if options.name and any(
                word not in report.name.upper() for word in _name_words(options.name)
            ):
                raise UpstreamError(f"CMS report {report.report_id} breaks the name filter")
            if not first <= report.fy_begin <= last or finish < begin:
                raise UpstreamError(
                    f"CMS report {report.report_id} is outside the {options.report_year} release"
                )
            if report.report_id in seen:
                raise UpstreamError(f"CMS returned report {report.report_id} twice in one page")
            seen.add(report.report_id)
            order = (0, report.ccn, int(report.report_id))
            if options.min_beds is not None:
                beds = _int_or_none(getattr(report, f"beds_{options.bed_measure}"))
                if beds is None or beds < options.min_beds:
                    raise UpstreamError(f"CMS report {report.report_id} breaks the bed filter")
                order = (-beds, "", int(report.report_id))
            if previous is not None and order < previous:
                raise UpstreamError(f"CMS report {report.report_id} breaks the bed filter or order")
            previous = order

    @staticmethod
    def _limitations(options: HospitalSearch) -> str:
        parts = [
            "Hospitals report beds as of the last day of the cost reporting period. "
            "These figures cannot establish licensed, staffed or open beds today. "
            "The hospital measure counts the hospital itself. The total measure adds subproviders, "
            "such as a nursing home or psychiatric unit, so it can be far larger.",
            "Certified beds in cms-provider-metrics facilities.search come from another file and "
            "can be several times higher, because a hospital can be certified for beds it does not "
            "run.",
            "A hospital can have more than one report in a release. Check the CMS number "
            "and both dates before counting facilities.",
            "Reports with no value for the chosen bed measure are left out when min_beds is set.",
        ]
        if options.report_year != max(_RELEASES):
            parts.append(
                f"A newer release ({max(_RELEASES)}) exists. This is the {options.report_year} one."
            )
        return " ".join(parts)

    @staticmethod
    def _record(
        options: HospitalSearch, release: _Release, report: _Report
    ) -> dict[str, JsonValue]:
        begin, finish = date.fromisoformat(report.fy_begin), date.fromisoformat(report.fy_end)
        beds = {
            "total": _int_or_none(report.beds_total),
            "hospital": _int_or_none(report.beds_hospital),
            "adults_peds": _int_or_none(report.beds_adults_peds),
        }
        inside, every = beds["hospital"], beds["total"]
        outside = every - inside if inside is not None and every is not None else None
        return {
            "id": primitive_id("cms-hospitals", options.report_year, report.report_id),
            "report_id": report.report_id,
            "ccn": report.ccn,
            "name": report.name,
            "address": _text_or_none(report.street),
            "city": _text_or_none(report.city),
            "state": report.state,
            "zip": _text_or_none(report.zip_code.rstrip("-")),
            "county": _text_or_none(report.county),
            "bed_measure": options.bed_measure,
            "beds": beds[options.bed_measure],
            "beds_total": beds["total"],
            "beds_hospital": beds["hospital"],
            "beds_adults_peds": beds["adults_peds"],
            "beds_outside_hospital": outside,
            "bed_note": (
                "Most beds counted in beds_total are outside the hospital itself, such as in a "
                "nursing home or psychiatric unit."
                if outside is not None and inside is not None and outside > inside
                else None
            ),
            "fiscal_year_begin": report.fy_begin,
            "fiscal_year_end": report.fy_end,
            "period_days": (finish - begin).days + 1,
            "report_year": options.report_year,
            "facility_type": _text_or_none(report.facility_type),
            "provider_type": _text_or_none(report.provider_type),
            "control_code": _text_or_none(report.control_code),
            "rural_urban": _text_or_none(report.rural_urban),
            "url": _record_url(release.dataset_id, report.report_id),
        }

    def _organization(self, record: dict[str, JsonValue]) -> Primitive:
        def text(key: str) -> str | None:
            value = record.get(key)
            return value if isinstance(value, str) else None

        city = text("city")
        location = ", ".join(part for part in (city, text("state")) if part) or None
        line = ", ".join(part for part in (text("address"), location, text("zip")) if part) or None
        beds = record.get("beds")
        attributes = {
            key: record[key]
            for key in (
                "beds",
                "bed_measure",
                "beds_total",
                "beds_hospital",
                "beds_adults_peds",
                "bed_note",
                "fiscal_year_begin",
                "fiscal_year_end",
                "period_days",
                "report_year",
                "facility_type",
                "provider_type",
                "control_code",
                "rural_urban",
                "county",
            )
            if record.get(key) is not None
        }
        name = text("name") or "Unnamed hospital"
        return Organization(
            id=text("id") or primitive_id(self.provider_id, record.get("report_id")),
            provider=self.provider_id,
            title=name,
            name=name,
            summary=(
                f"{beds if isinstance(beds, int) else 'Not reported:'} beds for the period "
                f"{record['fiscal_year_begin']} to {record['fiscal_year_end']}"
            ),
            url=text("url"),
            identifiers={"ccn": str(record["ccn"]), "cost_report_id": str(record["report_id"])},
            headquarters=line,
            location=location,
            industry="Hospital",
            attributes=attributes,
        )
