"""B2B account and business-register adapters built on keyless, free upstream APIs.

Sources: BrasilAPI (Brazil, Receita Federal CNPJ), the Finnish Patent and
Registration Centre YTJ open-data API, FINRA BrokerCheck (US registered firms),
the European Commission VIES VAT validation service, and findthatcharity.uk
(aggregation of the official UK Charity Commission register). Every capability
returns one shared organisation record shape so callers can merge registries on
`identifiers`, alongside registry-published officers, partners, and contacts.
"""

from __future__ import annotations

import json
import re
from typing import cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id, string_value
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int


def _obj(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _items(value: JsonValue | None) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _objects(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    return [item for item in _items(value) if isinstance(item, dict)]


def _text(item: dict[str, JsonValue], key: str) -> str | None:
    return string_value(item.get(key))


def _current_descriptions(entries: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    """Flatten descriptions of PRH entries that are still current, newest first."""
    descriptions: list[dict[str, JsonValue]] = []
    for entry in reversed(entries):
        if entry.get("endDate"):
            continue
        descriptions.extend(_objects(entry.get("descriptions")))
    return descriptions


def _pick_description(
    descriptions: list[dict[str, JsonValue]], languages: tuple[str, ...] = ("3", "1")
) -> str | None:
    """Pick a human-readable PRH description, English first."""
    for language in languages:
        for description in reversed(descriptions):
            if description.get("languageCode") == language:
                text = _text(description, "description")
                if text:
                    return text
    return None


def _record(
    *,
    record_id: str,
    name: str,
    record_url: str = "",
    legal_name: str | None = None,
    registration_number: str | None = None,
    jurisdiction: str | None = None,
    registration_date: str | None = None,
    legal_form: str | None = None,
    status: str | None = None,
    address: str | None = None,
    location: str | None = None,
    website: str | None = None,
    industry: str | None = None,
    identifiers: dict[str, str | None] | None = None,
    extra: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    base: dict[str, JsonValue] = {
        "id": record_id,
        "name": name,
        "legal_name": legal_name,
        "registration_number": registration_number,
        "jurisdiction": jurisdiction,
        "registration_date": registration_date,
        "legal_form": legal_form,
        "status": status,
        "address": address,
        "location": location,
        "website": website,
        "industry": industry,
        "record_url": record_url,
        "identifiers": {key: value for key, value in (identifiers or {}).items() if value},
    }
    if extra:
        for key, value in extra.items():
            if value is not None:
                base[key] = value
    return base


_CORE_RECORD_KEYS = frozenset(
    {
        "id",
        "name",
        "legal_name",
        "registration_number",
        "jurisdiction",
        "address",
        "location",
        "website",
        "industry",
        "record_url",
        "identifiers",
    }
)


def _organization(provider: str, record: dict[str, JsonValue]) -> Primitive:
    name = string_value(record.get("name")) or "Unnamed organization"
    identifiers = {
        key: value
        for key, value in (
            (key, string_value(value)) for key, value in _obj(record.get("identifiers")).items()
        )
        if value
    }
    attributes: dict[str, JsonValue] = {
        key: value
        for key, value in record.items()
        if key not in _CORE_RECORD_KEYS and value is not None and value != "" and value != []
    }
    return Organization(
        id=primitive_id(provider, record.get("id")),
        provider=provider,
        title=name,
        name=name,
        legal_name=string_value(record.get("legal_name")),
        url=string_value(record.get("record_url")) or None,
        identifiers=identifiers,
        jurisdiction=string_value(record.get("jurisdiction")),
        headquarters=string_value(record.get("address")),
        location=string_value(record.get("location")),
        website=string_value(record.get("website")),
        industry=string_value(record.get("industry")),
        attributes=attributes,
    )


def _single(record: dict[str, JsonValue], url: str, provider: str) -> AdapterResult:
    return AdapterResult(
        data={"record": record},
        source_urls=[url],
        primitives=[_organization(provider, record)],
    )


# --------------------------------------------------------------------------- Brazil


BRASILAPI_HOSTS = ("brasilapi.com.br",)
BRASILAPI_CNPJ_URL = "https://brasilapi.com.br/api/cnpj/v1/{cnpj}"


class BrasilCnpjOptions(BaseModel, extra="forbid"):
    cnpj: str = Field(pattern=r"^[0-9]{14}$", description="14-digit CNPJ, digits only.")


def _brasil_address(row: dict[str, JsonValue]) -> str | None:
    street = " ".join(
        part
        for part in (
            _text(row, "descricao_tipo_de_logradouro"),
            _text(row, "logradouro"),
            _text(row, "numero"),
            _text(row, "complemento"),
        )
        if part
    )
    tail = " ".join(
        part for part in (_text(row, "bairro"), _text(row, "municipio"), _text(row, "uf")) if part
    )
    return ", ".join(part for part in (street, tail) if part) or None


def _brasil_record(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    cnpj = string_value(row.get("cnpj")) or ""
    industry = _text(row, "cnae_fiscal_descricao")
    cnae_code = row.get("cnae_fiscal")
    phones = [
        p
        for p in (_text(row, "ddd_telefone_1"), _text(row, "ddd_telefone_2"))
        if p
    ]
    qsa_raw = _objects(row.get("qsa"))
    partners: list[JsonValue] = [
        {
            k: v
            for k, v in (
                ("name", _text(p, "nome_socio")),
                ("role", _text(p, "qualificacao_socio")),
                ("entry_date", _text(p, "data_entrada_sociedade")),
                ("representative", _text(p, "nome_representante_legal")),
            )
            if v is not None
        }
        for p in qsa_raw
        if _text(p, "nome_socio")
    ]
    capital = row.get("capital_social")
    extra: dict[str, JsonValue] = {}
    if trade_name := _text(row, "nome_fantasia"):
        extra["trade_name"] = trade_name
    if email := _text(row, "email"):
        extra["email"] = email
    if phones:
        extra["phone"] = phones[0]
        extra["phones"] = list(phones)
    if fax := _text(row, "ddd_fax"):
        extra["fax"] = fax
    if isinstance(capital, (int, float)) and not isinstance(capital, bool):
        extra["capital_social"] = capital
    if porte := _text(row, "porte"):
        extra["company_size"] = porte
    if partners:
        extra["partners"] = partners
    return _record(
        record_id=cnpj,
        name=_text(row, "razao_social") or cnpj,
        legal_name=_text(row, "razao_social"),
        registration_number=cnpj or None,
        jurisdiction="BR",
        registration_date=_text(row, "data_inicio_atividade"),
        legal_form=_text(row, "natureza_juridica"),
        status=_text(row, "descricao_situacao_cadastral"),
        address=_brasil_address(row),
        location=", ".join(part for part in (_text(row, "municipio"), _text(row, "uf")) if part)
        or None,
        industry=industry,
        record_url="",
        identifiers={
            "cnpj": cnpj,
            "cnae": str(cnae_code) if isinstance(cnae_code, (int, float)) else None,
        },
        extra=extra,
    )


class BrasilApiAdapter(SourceAdapter):
    provider_id = "brasilapi"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="BrasilAPI (Receita Federal CNPJ)",
            description=(
                "Read one Brazilian company by 14-digit CNPJ: legal name, CNAE industry, "
                "registered address, legal form and registration status."
            ),
            homepage="https://brasilapi.com.br",
            license="Community aggregation of Receita Federal open data; BrasilAPI MIT",
            attribution="BrasilAPI / Receita Federal do Brasil",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.get",
                    summary="Get one Brazilian company by 14-digit CNPJ (digits only).",
                    input_model=BrasilCnpjOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "companies.get":
            cnpj = cast(BrasilCnpjOptions, options).cnpj
            result = await self._http.get(
                BRASILAPI_CNPJ_URL.format(cnpj=cnpj), allowed_hosts=BRASILAPI_HOSTS
            )
            if result.status_code == 404:
                raise ResourceNotFound(f"Brazilian company not found: CNPJ {cnpj}")
            ensure_success(result, provider=self.provider_id)
            record = _brasil_record(as_object(result.json(), context="BrasilAPI CNPJ response"))
            return _single(record, result.url, self.provider_id)
        raise UpstreamError(f"Unsupported capability: {capability_id}")


# --------------------------------------------------------------------------- Finland


PRH_HOSTS = ("avoindata.prh.fi",)
PRH_SEARCH_URL = "https://avoindata.prh.fi/opendata-ytj-api/v3/companies"
PRH_PAGE_SIZE = 100


class PrhSearchOptions(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=200, description="Company name fragment.")
    limit: int = Field(default=10, ge=1, le=50)


def _prh_current_text(entries: list[dict[str, JsonValue]], fallback: str | None) -> str | None:
    """Latest current PRH name, else the most recent historical name, else the fallback."""
    current: list[str] = []
    historical: list[str] = []
    for entry in entries:
        text = string_value(entry.get("name"))
        if not text:
            continue
        (historical if entry.get("endDate") else current).append(text)
    if current:
        return current[-1]
    if historical:
        return historical[-1]
    return fallback


def _prh_address(rows: list[dict[str, JsonValue]]) -> tuple[str | None, str | None]:
    for row in rows:
        street = _text(row, "street")
        parts = [
            part
            for part in (
                _text(row, "street"),
                _text(row, "postCode"),
                _text(row, "city"),
            )
            if part
        ]
        if street or parts:
            return ", ".join(parts) or None, _text(row, "city")
    return None, None


def _prh_record(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    business_id = _text(_obj(row.get("businessId")), "value") or ""
    names = _objects(row.get("names"))
    name = _prh_current_text(names, business_id) or business_id
    address, location = _prh_address(_objects(row.get("addresses")))
    industry_code = _text(_obj(row.get("mainBusinessLine")), "type")
    return _record(
        record_id=business_id,
        name=name,
        legal_name=name,
        registration_number=business_id or None,
        jurisdiction="FI",
        registration_date=_text(_obj(row.get("businessId")), "registrationDate"),
        legal_form=_pick_description(_current_descriptions(_objects(row.get("companyForms")))),
        status=_text(row, "tradeRegisterStatus"),
        address=address,
        location=location,
        industry=(
            _pick_description(_objects(_obj(row.get("mainBusinessLine")).get("descriptions")))
        )
        or None,
        record_url="",
        identifiers={"business_id": business_id, "industry_code": industry_code},
    )


class PrhAdapter(SourceAdapter):
    provider_id = "finland-prh"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="PRH YTJ Open Data (Finland)",
            description=(
                "Search Finnish business registrations by name. Returns the YTJ "
                "business ID, industry, company form and address."
            ),
            homepage="https://avoindata.prh.fi/ytj.html",
            license="CC BY 4.0 (PRH open data)",
            attribution="Finnish Patent and Registration Centre (PRH), YTJ open data",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary="Search Finnish registered companies by name.",
                    input_model=PrhSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "companies.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        parsed = cast(PrhSearchOptions, options)
        result = await self._http.get(
            PRH_SEARCH_URL,
            allowed_hosts=PRH_HOSTS,
            params={"name": parsed.name},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="PRH YTJ response")
        rows = _objects(payload.get("companies"))[: parsed.limit]
        records = [_prh_record(row) for row in rows]
        total = optional_int(payload.get("totalResults"))
        return AdapterResult(
            data={"records": records, "count": len(records), "reported_total": total},
            source_urls=[result.url],
            page=Page(total=total),
            primitives=[_organization(self.provider_id, record) for record in records],
        )


# --------------------------------------------------------------------------- United States


FINRA_HOSTS = ("api.brokercheck.finra.org",)
FINRA_SEARCH_URL = "https://api.brokercheck.finra.org/search/firm"
FINRA_RECORD_URL = "https://brokercheck.finra.org/firm/{firm_id}"


class FinraSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200, description="Firm name fragment.")
    limit: int = Field(default=10, ge=1, le=25)
    page: int = Field(default=0, ge=0, le=100)


def _finra_location(source: dict[str, JsonValue]) -> tuple[str | None, str | None]:
    raw = string_value(source.get("firm_ia_address_details"))
    if not raw:
        return None, None
    try:
        details = json.loads(raw)
    except ValueError:
        return None, None
    if not isinstance(details, dict):
        return None, None
    office = details.get("officeAddress")
    office = office if isinstance(office, dict) else {}
    parts = [
        part
        for part in (
            string_value(office.get("streetAddress1")),
            string_value(office.get("city")),
            string_value(office.get("state")),
        )
        if part
    ]
    city = string_value(office.get("city"))
    state = string_value(office.get("state"))
    return (
        ", ".join(parts) or None,
        ", ".join(part for part in (city, state) if part) or None,
    )


def _finra_record(source: dict[str, JsonValue]) -> dict[str, JsonValue]:
    firm_id = string_value(source.get("firm_source_id")) or ""
    scope = string_value(source.get("firm_ia_scope"))
    address, location = _finra_location(source)
    return _record(
        record_id=firm_id,
        name=string_value(source.get("firm_name")) or firm_id,
        registration_number=firm_id or None,
        jurisdiction="US",
        status="active" if scope == "ACTIVE" else "inactive" if scope else None,
        address=address,
        location=location,
        record_url=FINRA_RECORD_URL.format(firm_id=firm_id) if firm_id else "",
        identifiers={
            "finra_firm_id": firm_id,
            "ia_scope": scope,
        },
    )


class FinraBrokerCheckAdapter(SourceAdapter):
    provider_id = "finra-brokercheck"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FINRA BrokerCheck (United States)",
            description=(
                "Search US investment adviser and broker-dealer firms registered with FINRA "
                "by name: registration scope, location and BrokerCheck profile."
            ),
            homepage="https://brokercheck.finra.org",
            license="Public regulatory disclosure data; FINRA terms apply",
            attribution="FINRA BrokerCheck",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary="Search US registered securities firms by name.",
                    input_model=FinraSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "companies.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        parsed = cast(FinraSearchOptions, options)
        result = await self._http.get(
            FINRA_SEARCH_URL,
            allowed_hosts=FINRA_HOSTS,
            params={
                "query": parsed.query,
                "nrows": parsed.limit,
                "start": parsed.page * parsed.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="BrokerCheck response")
        hits = _obj(payload.get("hits"))
        total = optional_int(hits.get("total"))
        listed = hits.get("hits")
        # Null hits next to FINRA's own code for success state that no firm matches.
        states_none = payload.get("hits", "missing") is None and payload.get("errorCode") == 0
        if not isinstance(listed, list) and total != 0 and not states_none:
            raise UpstreamError(
                "BrokerCheck response has no list of firms. The answer could not be read, so it "
                "is not evidence that nothing exists"
            )
        if not listed and total is not None and parsed.page * parsed.limit < total:
            raise UpstreamError(
                f"BrokerCheck response lists no firms but gives a total of {total}, so it is not "
                "evidence that nothing exists"
            )
        found = _items(listed)
        rows = [
            source
            for hit in found
            if (source := _obj(_obj(hit).get("_source")))
            and _text(source, "firm_source_id")
            and _text(source, "firm_name")
        ]
        if found and not rows:
            raise UpstreamError(
                "BrokerCheck firms could not be read, so this is not evidence that nothing exists"
            )
        records = [_finra_record(row) for row in rows]
        has_more = total is not None and (parsed.page + 1) * parsed.limit < total
        data: dict[str, JsonValue] = {
            "records": cast(JsonValue, records),
            "count": len(records),
            "total": total,
        }
        if skipped := len(found) - len(rows):
            data["note"] = f"{skipped} of {len(found)} firms could not be read and were left out."
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=str(parsed.page + 1) if has_more else None, total=total),
            primitives=[_organization(self.provider_id, record) for record in records],
        )


# --------------------------------------------------------------------------- European Union


VIES_HOSTS = ("ec.europa.eu",)
VIES_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/ms/{country_code}/vat/{vat_number}"


class ViesCheckOptions(BaseModel, extra="forbid"):
    country_code: str = Field(pattern=r"^[A-Z]{2}$", description="VIES member-state code.")
    vat_number: str = Field(
        pattern=r"^[0-9A-Za-z]{2,15}$",
        description="VAT registration number without the country prefix.",
    )


def _vies_record(
    payload: dict[str, JsonValue], country_code: str, vat_number: str
) -> dict[str, JsonValue]:
    is_valid = payload.get("isValid") is True
    return _record(
        record_id=f"{country_code}{vat_number}",
        name=_text(payload, "name") or f"VAT {country_code}{vat_number}",
        registration_number=f"{country_code}{vat_number}",
        jurisdiction=country_code,
        status="valid" if is_valid else "invalid",
        address=_text(payload, "address"),
        record_url="https://ec.europa.eu/taxation_customs/vies/",
        identifiers={"vat": f"{country_code}{vat_number}"},
    )


class ViesAdapter(SourceAdapter):
    provider_id = "eu-vies"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.vat_check"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="VIES VAT validation (European Commission)",
            description=(
                "Validate an EU VAT registration number against the official VIES service and "
                "read the registered trader name and address when the member state publishes them."
            ),
            homepage="https://ec.europa.eu/taxation_customs/vies/",
            license="European Commission public service information",
            attribution="European Commission (VIES)",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.vat_check",
                    summary="Validate one EU VAT registration number with the VIES service.",
                    input_model=ViesCheckOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "companies.vat_check":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        parsed = cast(ViesCheckOptions, options)
        result = await self._http.get(
            VIES_URL.format(country_code=parsed.country_code, vat_number=parsed.vat_number),
            allowed_hosts=VIES_HOSTS,
        )
        if result.status_code in (400, 404):
            raise ResourceNotFound(f"VIES could not check {parsed.country_code}{parsed.vat_number}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="VIES response")
        if not isinstance(payload.get("isValid"), bool) or payload.get("userError") not in (
            None,
            "VALID",
            "INVALID",
        ):
            raise UpstreamError("VIES did not provide a validation result")
        record = _vies_record(payload, parsed.country_code, parsed.vat_number)
        return AdapterResult(
            data={"record": record, "valid": payload.get("isValid") is True},
            source_urls=[result.url],
            primitives=[_organization(self.provider_id, record)],
        )


# --------------------------------------------------------------------------- United Kingdom


FINDTHATCHARITY_HOSTS = ("findthatcharity.uk",)
FINDTHATCHARITY_URL = "https://findthatcharity.uk/orgid/{orgid}.json"


class CharitySearchOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=5, ge=1, le=20)


class FindThatCharityOptions(BaseModel, extra="forbid"):
    orgid: str = Field(
        pattern=r"^GB-CHC-[0-9]{5,7}$",
        description="Charity Commission orgid, for example GB-CHC-202918.",
    )


def _findthatcharity_record(row: dict[str, JsonValue], orgid: str) -> dict[str, JsonValue]:
    charity_number = string_value(row.get("charityNumber"))
    active = row.get("active")
    return _record(
        record_id=orgid,
        name=string_value(row.get("name")) or orgid,
        registration_number=charity_number,
        jurisdiction="GB",
        registration_date=_text(row, "dateRegistered"),
        legal_form=_text(row, "organisationTypePrimary"),
        status=("active" if active else "removed") if isinstance(active, bool) else None,
        website=_text(row, "url"),
        record_url=f"https://findthatcharity.uk/orgid/{orgid}",
        identifiers={
            "charity_number": charity_number,
            "company_number": string_value(row.get("companyNumber")),
        },
    )


class FindThatCharityAdapter(SourceAdapter):
    provider_id = "uk-findthatcharity"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"organizations.get", "organizations.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="findthatcharity.uk (UK charities)",
            description=(
                "Find registered charities in England and Wales by name, then read the "
                "registration date, status and linked company number by Charity Commission ID."
            ),
            homepage="https://findthatcharity.uk",
            license=(
                "Charity Commission register data under the Open Government Licence; "
                "aggregation CC0"
            ),
            attribution="findthatcharity.uk / The Charity Commission for England and Wales",
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.get",
                    summary="Get one UK charity by orgid such as GB-CHC-202918.",
                    input_model=FindThatCharityOptions,
                ),
                CapabilityDescriptor(
                    id="organizations.search",
                    summary="Find England and Wales registrations by UK charity name.",
                    input_model=CharitySearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "organizations.search":
            return await self._search(cast(CharitySearchOptions, options))
        if capability_id != "organizations.get":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        orgid = cast(FindThatCharityOptions, options).orgid
        result = await self._http.get(
            FINDTHATCHARITY_URL.format(orgid=orgid), allowed_hosts=FINDTHATCHARITY_HOSTS
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"UK charity not found: orgid {orgid}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="findthatcharity response")
        record = _findthatcharity_record(payload, orgid)
        return _single(record, result.url, self.provider_id)

    async def _search(self, options: CharitySearchOptions) -> AdapterResult:
        query = {"query": options.query, "limit": options.limit, "type": "registered-charity"}
        result = await self._http.get(
            "https://findthatcharity.uk/reconcile",
            allowed_hosts=FINDTHATCHARITY_HOSTS,
            params={"queries": json.dumps({"q0": query}, separators=(",", ":"))},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="findthatcharity reconciliation")
        group = as_object(body.get("q0"), context="findthatcharity query result")
        records = []
        seen = set()
        for item in as_list(group.get("result"), context="findthatcharity candidates"):
            match = as_object(item, context="charity candidate")
            orgid = string_value(match.get("id"))
            name = string_value(match.get("name"))
            if not orgid or not name:
                raise UpstreamError("Charity search returned a candidate without a name or ID")
            if orgid in seen or not re.fullmatch(r"GB-CHC-[0-9]{5,7}", orgid):
                continue
            seen.add(orgid)
            number = orgid.removeprefix("GB-CHC-")
            records.append(
                _record(
                    record_id=orgid,
                    name=name.removesuffix(f" ({orgid})").strip(),
                    registration_number=number,
                    jurisdiction="GB",
                    identifiers={"charity_number": number, "orgid": orgid},
                    record_url=f"https://findthatcharity.uk/orgid/{orgid}",
                )
            )
            if len(records) == options.limit:
                break
        return AdapterResult(
            data={
                "query": options.query,
                "records": records,
                "count": len(records),
                "limitations": (
                    "These are name suggestions in England and Wales. Verify the exact "
                    "name, number and status on the registration before linking a charity."
                ),
            },
            source_urls=[result.url],
            primitives=[_organization(self.provider_id, r) for r in records],
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        BrasilApiAdapter(http),
        PrhAdapter(http),
        FinraBrokerCheckAdapter(http),
        ViesAdapter(http),
        FindThatCharityAdapter(http),
    ]
