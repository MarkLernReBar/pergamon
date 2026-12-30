"""Read the public registration fields from one named UK charity register."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, JsonValue, ValidationError

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.accounts_sources import _organization, _record, _single
from pergamon.providers.base import SourceAdapter

_HOST = "opencharities.uk"
_ROOT = f"https://{_HOST}"
_ORG = r"^(?:ew/[0-9]{1,7}|sc/SC[0-9]{6}|ni/[0-9]{6})$"
Register = Literal["ew", "sc", "ni"]
REGISTER_CODES: dict[str, Register] = {"EW": "ew", "SC": "sc", "NI": "ni"}
REGISTERS = {"ew": "England and Wales", "sc": "Scotland", "ni": "Northern Ireland"}


class CharityQuery(BaseModel, extra="forbid", str_strip_whitespace=True):
    country: Register = Field(description="ew England and Wales, sc Scotland, ni Northern Ireland")
    query: str = Field(min_length=1, max_length=200)
    page: int = Field(default=1, ge=1)


class CharityNumber(BaseModel, extra="forbid"):
    orgid: str = Field(pattern=_ORG, description="Register and number returned by search")


class _Entry(BaseModel, strict=True, str_strip_whitespace=True):
    name: str = Field(min_length=1)
    charity_number: str = Field(min_length=1)
    status: str | None = None
    town: str | None = None
    postcode: str | None = None
    latest_income: int | float | None = None
    fin_period_end: str | None = None
    about: str | None = None

    def record(self, register: Register) -> dict[str, JsonValue]:
        orgid = CharityNumber(orgid=f"{register}/{self.charity_number}").orgid
        identifiers: dict[str, str | None] = {"orgid": orgid, "charity_number": self.charity_number}
        extra: dict[str, JsonValue] = {}
        address: str | None = None
        website: str | None = None
        location = ", ".join(part for part in (self.town, self.postcode) if part) or None
        if self.latest_income is not None:
            extra["latest_income"] = self.latest_income
        if self.fin_period_end:
            extra["fin_period_end"] = self.fin_period_end
        if self.about:
            extra["about"] = self.about
        if isinstance(self, _Detail):
            if self.company_number:
                identifiers["company_number"] = self.company_number
            address = self.address
            website = self.website
            if self.phone:
                extra["phone"] = self.phone
            if self.email:
                extra["email"] = self.email
            if self.trustees:
                extra["trustees"] = list(self.trustees)
            if self.latest_expenditure is not None:
                extra["latest_expenditure"] = self.latest_expenditure
            if self.financial_years:
                extra["financial_years"] = list(self.financial_years)
            if self.activities:
                extra["activities"] = self.activities
            if self.area_of_benefit:
                extra["area_of_benefit"] = self.area_of_benefit
            if self.postcode and not location:
                location = self.postcode
        return _record(
            record_id=orgid,
            name=self.name,
            registration_number=self.charity_number,
            jurisdiction=REGISTERS[register],
            registration_date=self.date_registered if isinstance(self, _Detail) else None,
            legal_form=self.legal_form if isinstance(self, _Detail) else None,
            address=address,
            location=location,
            website=website,
            identifiers=identifiers,
            status=self.status,
            record_url=f"{_ROOT}/{orgid}",
            extra=extra,
        )


class _Suggestion(_Entry):
    country: Register
    id: str = Field(pattern=_ORG)


class _Detail(_Entry):
    country_code: Literal["EW", "SC", "NI"]
    date_registered: str | None = None
    legal_form: str | None = None
    company_number: str | None = None
    address: str | None = None
    phone: str | None = None
    email: str | None = None
    website: str | None = None
    trustees: list[JsonValue] | None = None
    latest_expenditure: int | float | None = None
    financial_years: list[JsonValue] | None = None
    activities: str | None = None
    area_of_benefit: str | None = None


class _Search(BaseModel, strict=True):
    query: str
    filters: dict[str, JsonValue]
    page: int
    count: int = Field(ge=0)
    count_capped: bool
    next: str | None
    results: list[_Suggestion]
    error: str | None = None


class OpenCharitiesAdapter(SourceAdapter):
    provider_id = "opencharities"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"organizations.search", "organizations.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenCharities",
            description=(
                "UK charity register data for England and Wales, Scotland and Northern Ireland. "
                "Includes names, trustees, contacts, addresses, financials, registration dates, "
                "legal forms and linked company numbers."
            ),
            homepage=_ROOT,
            license="Check the relevant regulator's terms before republishing register data.",
            attribution=(
                "OpenCharities. Registers of the Charity Commission for England and Wales, "
                "the Scottish Charity Regulator and the Charity Commission for Northern Ireland."
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.search",
                    summary="Search a UK charity register by name. Up to 25 results per page.",
                    input_model=CharityQuery,
                ),
                CapabilityDescriptor(
                    id="organizations.get",
                    summary="Read a charity registration by register and charity number.",
                    input_model=CharityNumber,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if capability_id == "organizations.search" and isinstance(options, CharityQuery):
                return await self._search(options)
            if capability_id == "organizations.get" and isinstance(options, CharityNumber):
                return await self._get(options)
        except ValidationError:
            raise UpstreamError("Invalid OpenCharities register response") from None
        raise UpstreamError(f"Unsupported OpenCharities request: {capability_id}")

    async def _get(self, options: CharityNumber) -> AdapterResult:
        result = await self._http.get(f"{_ROOT}/{options.orgid}.json", allowed_hosts=(_HOST,))
        if result.status_code == 404:
            raise ResourceNotFound(f"Charity registration not found: {options.orgid}")
        ensure_success(result, provider=self.provider_id)
        detail = _Detail.model_validate(result.json())
        register = REGISTER_CODES[detail.country_code]
        if f"{register}/{detail.charity_number}" != options.orgid:
            raise UpstreamError("Charity registration differs from the requested ID")
        record = detail.record(register)
        return _single(record, result.url, self.provider_id)

    async def _search(self, options: CharityQuery) -> AdapterResult:
        result = await self._http.get(
            f"{_ROOT}/search.json",
            allowed_hosts=(_HOST,),
            params={"q": options.query, "country": options.country, "page": options.page},
        )
        ensure_success(result, provider=self.provider_id)
        page = _Search.model_validate(result.json())
        if (
            page.error
            or page.query != options.query
            or page.filters.get("country") != options.country
            or page.page != options.page
        ):
            raise UpstreamError("OpenCharities did not confirm the requested search")
        records = []
        for match in page.results:
            if (
                match.country != options.country
                or match.id != f"{options.country}/{match.charity_number}"
            ):
                raise UpstreamError("Inconsistent charity number or register in search results")
            records.append(match.record(options.country))
        total = None if page.count_capped else page.count
        note = (
            "Search includes former charities. Confirm the number and status on the detail record."
        )
        if page.count_capped:
            note += " The publisher stops counting at 1,000."
        return AdapterResult(
            data={
                "query": options.query,
                "records": records,
                "count": len(records),
                "total": total,
                "count_capped": page.count_capped,
                "limitations": note,
            },
            source_urls=[result.url],
            page=Page(next_cursor=str(options.page + 1) if page.next else None, total=total),
            primitives=[_organization(self.provider_id, r) for r in records],
        )
