"""Public business-registry adapters built on keyless, free upstream APIs.

Sources: Recherche d'entreprises (France, SIREN), Brønnøysund Register Centre
(Norway, organisasjonsnummer), ProPublica Nonprofit Explorer (US, EIN), and the
Research Organization Registry (ROR ID). Every capability returns one shared
organization record shape so callers can merge registries on `identifiers`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from typing import cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id, string_value
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.france_market import (
    FranceMarketOptions,
    build_market_result,
    market_params,
)
from pergamon.providers.utils import (
    as_object,
    identified,
    listed,
    named_rows,
    optional_int,
    site_fields,
)


def _obj(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _items(value: JsonValue | None) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _objects(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    return [item for item in _items(value) if isinstance(item, dict)]


def _text(item: Mapping[str, JsonValue], key: str) -> str | None:
    return string_value(item.get(key))


def _record(
    *,
    record_id: str,
    name: str,
    jurisdiction: str | None,
    record_url: str,
    legal_name: str | None = None,
    registration_number: str | None = None,
    registration_date: str | None = None,
    legal_form: str | None = None,
    status: str | None = None,
    address: str | None = None,
    location: str | None = None,
    website: str | None = None,
    industry: str | None = None,
    identifiers: Mapping[str, str | None] | None = None,
) -> dict[str, JsonValue]:
    return {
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
        **site_fields(website, name, legal_name),
        "industry": industry,
        "record_url": record_url,
        "identifiers": {key: value for key, value in (identifiers or {}).items() if value},
    }


_ATTRIBUTES = (
    "status",
    "status_note",
    "legal_form",
    "registration_date",
    "web_page",
    "website_text",
    # Norway
    "bankrupt_since",
    "winding_up",
    "winding_up_since",
    "forced_dissolution",
    "forced_dissolution_since",
    "deleted_on",
    # France
    "establishments",
    "establishments_open",
    "head_office_status",
    "head_office_closed_on",
    "ceased_on",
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
        if key in _ATTRIBUTES and value is not None
    }
    return Organization(
        id=primitive_id(provider, record.get("id")),
        provider=provider,
        title=name,
        name=name,
        legal_name=string_value(record.get("legal_name")),
        url=string_value(record.get("record_url")),
        identifiers=identifiers,
        jurisdiction=string_value(record.get("jurisdiction")),
        headquarters=string_value(record.get("address")),
        location=string_value(record.get("location")),
        website=string_value(record.get("website")),
        industry=string_value(record.get("industry")),
        attributes=attributes,
    )


RecordBuilder = Callable[[dict[str, JsonValue]], dict[str, JsonValue]]


def _records_and_primitives(
    provider: str, rows: list[JsonValue], build: RecordBuilder, *, context: str
) -> tuple[list[JsonValue], list[Primitive], dict[str, JsonValue]]:
    """The rows that carry their own ID, and a note when some do not."""
    records = [build(row) for row in _objects(rows)]
    built, note = named_rows(records, len(rows), "id", context=context)
    return list(built), [_organization(provider, record) for record in built], note


# --------------------------------------------------------------------------- France


FRANCE_HOSTS = ("recherche-entreprises.api.gouv.fr",)
FRANCE_SEARCH_URL = "https://recherche-entreprises.api.gouv.fr/search"
FRANCE_RECORD_URL = "https://annuaire-entreprises.data.gouv.fr/entreprise/{siren}"
FRANCE_STATUS = {"A": "active", "C": "ceased", "F": "ceased"}


class FranceSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200, description="Company name, SIREN, or address.")
    limit: int = Field(default=10, ge=1, le=25, description="Upstream maximum is 25 per page.")
    page: int = Field(default=1, ge=1, le=100)


class FranceSirenOptions(BaseModel, extra="forbid"):
    siren: str = Field(pattern=r"^[0-9]{9}$")


def _france_record(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    siren = string_value(row.get("siren")) or ""
    siege = _obj(row.get("siege"))
    name = (
        string_value(row.get("nom_complet")) or string_value(row.get("nom_raison_sociale")) or siren
    )
    location = " ".join(
        part for part in (_text(siege, "code_postal"), _text(siege, "libelle_commune")) if part
    )
    status_code = string_value(row.get("etat_administratif"))
    status = FRANCE_STATUS.get(status_code, status_code) if status_code else None
    office_code = _text(siege, "etat_administratif")
    sites_open = optional_int(row.get("nombre_etablissements_ouverts"))
    note = None
    if status == "active":
        note = "active is the state of the company in the register, not of a site."
        if sites_open == 0:
            note += " None of its sites is open."
        if office_code == "F":
            note += " The head office in address is closed."
    industry = string_value(row.get("activite_principale"))
    record = _record(
        record_id=siren,
        name=name,
        legal_name=string_value(row.get("nom_raison_sociale")),
        registration_number=siren or None,
        jurisdiction="FR",
        registration_date=string_value(row.get("date_creation")),
        legal_form=string_value(row.get("nature_juridique")),
        status=status,
        address=_text(siege, "adresse"),
        location=location or None,
        industry=industry,
        record_url=FRANCE_RECORD_URL.format(siren=siren),
        identifiers={"siren": siren, "siret": _text(siege, "siret"), "naf": industry},
    )
    return record | {
        "status_note": note,
        "ceased_on": _text(row, "date_fermeture"),
        "establishments": optional_int(row.get("nombre_etablissements")),
        "establishments_open": sites_open,
        "head_office_status": {"A": "open", "F": "closed"}.get(office_code or "", office_code),
        "head_office_closed_on": _text(siege, "date_fermeture"),
    }


class FranceRechercheEntreprisesAdapter(SourceAdapter):
    provider_id = "fr-recherche-entreprises"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search", "companies.get", "companies.market"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Recherche d'entreprises (France)",
            description=(
                "Search French companies by name or SIREN and read open register details: "
                "legal form, NAF activity, head office, and administrative status."
            ),
            homepage="https://recherche-entreprises.api.gouv.fr",
            license=(
                "Underlying INSEE SIRENE and INPI RNE data under Licence Ouverte 2.0 (Etalab); "
                "public API operated by DINUM"
            ),
            attribution="Annuaire des Entreprises (DINUM)",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "Search the French company register by business name, SIREN or address."
                    ),
                    input_model=FranceSearchOptions,
                ),
                CapabilityDescriptor(
                    id="companies.get",
                    summary="Get one French company by 9-digit SIREN.",
                    input_model=FranceSirenOptions,
                ),
                CapabilityDescriptor(
                    id="companies.market",
                    summary=(
                        "List active legal entities by primary NAF code with an open "
                        "establishment in a department of France. Include local SIRET evidence."
                    ),
                    input_model=FranceMarketOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "companies.search":
            return await self._search(cast(FranceSearchOptions, options))
        if capability_id == "companies.get":
            return await self._get(cast(FranceSirenOptions, options))
        if capability_id == "companies.market":
            return await self._market(cast(FranceMarketOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _market(self, options: FranceMarketOptions) -> AdapterResult:
        result = await self._http.get(
            FRANCE_SEARCH_URL, allowed_hosts=FRANCE_HOSTS, params=market_params(options)
        )
        ensure_success(result, provider=self.provider_id)
        return build_market_result(result.json(), result.url, options)

    async def _query(self, query: str, limit: int, page: int) -> tuple[dict[str, JsonValue], str]:
        result = await self._http.get(
            FRANCE_SEARCH_URL,
            allowed_hosts=FRANCE_HOSTS,
            params={"q": query, "page": page, "per_page": limit},
        )
        ensure_success(result, provider=self.provider_id)
        return as_object(result.json(), context="recherche-entreprises response"), result.url

    async def _search(self, options: FranceSearchOptions) -> AdapterResult:
        payload, url = await self._query(options.query, options.limit, options.page)
        total = optional_int(payload.get("total_results"))
        context = "the French company register"
        rows = listed(
            payload.get("results"),
            context=context,
            total=total,
            start=(options.page - 1) * options.limit,
        )
        records, primitives, note = _records_and_primitives(
            self.provider_id, rows, _france_record, context=context
        )
        total_pages = optional_int(payload.get("total_pages"))
        next_cursor = (
            str(options.page + 1)
            if total_pages is not None and options.page < total_pages
            else None
        )
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                "total": total,
                "total_pages": total_pages,
                **note,
            },
            source_urls=[url],
            page=Page(next_cursor=next_cursor, total=total),
            primitives=primitives,
        )

    async def _get(self, options: FranceSirenOptions) -> AdapterResult:
        payload, url = await self._query(options.siren, 25, 1)
        rows = listed(
            payload.get("results"),
            context="the French company register",
            total=optional_int(payload.get("total_results")),
        )
        for row in _objects(rows):
            if string_value(row.get("siren")) == options.siren:
                record = _france_record(row)
                return AdapterResult(
                    data={"record": record},
                    source_urls=[url],
                    primitives=[_organization(self.provider_id, record)],
                )
        raise ResourceNotFound(f"French company not found: SIREN {options.siren}")


# --------------------------------------------------------------------------- Norway


BRREG_HOSTS = ("data.brreg.no",)
BRREG_ENTITIES_URL = "https://data.brreg.no/enhetsregisteret/api/enheter"
BRREG_ENTITY_URL = "https://data.brreg.no/enhetsregisteret/api/enheter/{orgnr}"
BRREG_RECORD_URL = "https://data.brreg.no/enhetsregisteret/oppslag/enheter/{orgnr}"


class BrregSearchOptions(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=10, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=1000, description="Zero-based upstream page.")


class BrregOrgNumberOptions(BaseModel, extra="forbid"):
    organisation_number: str = Field(pattern=r"^[0-9]{9}$")


def _join_address(address: dict[str, JsonValue]) -> tuple[str | None, str | None]:
    street = ", ".join(
        value for value in (string_value(line) for line in _items(address.get("adresse"))) if value
    )
    postal = " ".join(
        part for part in (_text(address, "postnummer"), _text(address, "poststed")) if part
    )
    location = ", ".join(part for part in (postal, _text(address, "kommune")) if part)
    return street or None, location or None


def _brreg_record(entity: dict[str, JsonValue]) -> dict[str, JsonValue]:
    orgnr = string_value(entity.get("organisasjonsnummer")) or ""
    address, location = _join_address(_obj(entity.get("forretningsadresse")))
    form = _obj(entity.get("organisasjonsform"))
    industry = _obj(entity.get("naeringskode1"))
    name = string_value(entity.get("navn")) or orgnr
    winding_up, forced = (
        value if isinstance(value := entity.get(key), bool) else None
        for key in ("underAvvikling", "underTvangsavviklingEllerTvangsopplosning")
    )
    deleted_on = _text(entity, "slettedato")
    status = "bankrupt" if entity.get("konkurs") is True else "registered"
    told = [
        text
        for text, applies in (
            ("is being wound up", winding_up),
            ("is in forced dissolution", forced),
            (f"was deleted on {deleted_on}", deleted_on),
        )
        if applies
    ]
    note = f"The register also says that it {' and '.join(told)}." if told else None
    record = _record(
        record_id=orgnr,
        name=name,
        legal_name=name,
        registration_number=orgnr or None,
        jurisdiction="NO",
        registration_date=_text(entity, "registreringsdatoEnhetsregisteret"),
        legal_form=_text(form, "beskrivelse"),
        status=status,
        address=address,
        location=location,
        website=_text(entity, "hjemmeside"),
        industry=_text(industry, "beskrivelse"),
        record_url=BRREG_RECORD_URL.format(orgnr=orgnr),
        identifiers={
            "organisation_number": orgnr,
            "nace": _text(industry, "kode"),
            "legal_form_code": _text(form, "kode"),
        },
    )
    return record | {
        "status_note": note,
        "bankrupt_since": _text(entity, "konkursdato"),
        "winding_up": winding_up,
        "winding_up_since": _text(entity, "underAvviklingDato"),
        "forced_dissolution": forced,
        # The register gives this date under the reason, such as no auditor or no accounts.
        "forced_dissolution_since": min(
            (
                day
                for key in entity
                if key.startswith("tvang") and key.endswith("Dato") and (day := _text(entity, key))
            ),
            default=None,
        ),
        "deleted_on": deleted_on,
    }


class BrregAdapter(SourceAdapter):
    provider_id = "brreg-enhetsregisteret"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"companies.search", "companies.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Brønnøysund Register Centre (Norway)",
            description=(
                "Search the Norwegian Register of Business Enterprises by name and read "
                "one entity by organisasjonsnummer (organisation number)."
            ),
            homepage="https://www.brreg.no",
            license="Norwegian Licence for Open Government Data (NLOD)",
            attribution="Brønnøysund Register Centre (Brønnøysundregistrene)",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.search",
                    summary="Search Norwegian registered entities by name.",
                    input_model=BrregSearchOptions,
                ),
                CapabilityDescriptor(
                    id="companies.get",
                    summary="Get one Norwegian entity by 9-digit organisasjonsnummer.",
                    input_model=BrregOrgNumberOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "companies.search":
            return await self._search(cast(BrregSearchOptions, options))
        if capability_id == "companies.get":
            return await self._get(cast(BrregOrgNumberOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BrregSearchOptions) -> AdapterResult:
        result = await self._http.get(
            BRREG_ENTITIES_URL,
            allowed_hosts=BRREG_HOSTS,
            params={"navn": options.name, "size": options.limit, "page": options.page},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Brønnøysund response")
        meta = _obj(payload.get("page"))
        total = optional_int(meta.get("totalElements"))
        total_pages = optional_int(meta.get("totalPages"))
        context = "the Norwegian company register"
        # The register leaves _embedded out when nothing fits. Its page block then says zero.
        rows = listed(
            _obj(payload.get("_embedded")).get("enheter"),
            context=context,
            total=total,
            start=options.page * options.limit,
            left_out_when_empty=True,
        )
        records, primitives, note = _records_and_primitives(
            self.provider_id, rows, _brreg_record, context=context
        )
        current = optional_int(meta.get("number"))
        page_number = options.page if current is None else current
        has_more = total_pages is not None and page_number + 1 < total_pages
        next_cursor = str(page_number + 1) if has_more else None
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                "total": total,
                "total_pages": total_pages,
                **note,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            primitives=primitives,
        )

    async def _get(self, options: BrregOrgNumberOptions) -> AdapterResult:
        orgnr = options.organisation_number
        result = await self._http.get(
            BRREG_ENTITY_URL.format(orgnr=orgnr), allowed_hosts=BRREG_HOSTS
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Norwegian entity not found: organisasjonsnummer {orgnr}")
        ensure_success(result, provider=self.provider_id)
        entity = as_object(result.json(), context="Brønnøysund entity")
        record = _brreg_record(
            identified(entity, "organisasjonsnummer", context="the Norwegian company record")
        )
        return AdapterResult(
            data={"record": record},
            source_urls=[result.url],
            primitives=[_organization(self.provider_id, record)],
        )


# --------------------------------------------------------------------------- United States


PROPUBLICA_HOSTS = ("projects.propublica.org",)
PROPUBLICA_SEARCH_URL = "https://projects.propublica.org/nonprofits/api/v2/search.json"
PROPUBLICA_ORG_URL = "https://projects.propublica.org/nonprofits/api/v2/organizations/{ein}.json"
PROPUBLICA_RECORD_URL = "https://projects.propublica.org/nonprofits/organizations/{ein}"
PROPUBLICA_PAGE_SIZE = 25


class NonprofitSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200, description="Organization name or keyword.")
    page: int = Field(default=0, ge=0, le=400, description="Zero-based page of 25 results.")
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class NonprofitEinOptions(BaseModel, extra="forbid"):
    ein: str = Field(
        pattern=r"^[0-9]{1,9}$",
        description="9-digit Employer Identification Number; leading zeros may be omitted.",
    )


def _us_ein_digits(value: JsonValue | None) -> str:
    raw = string_value(value) or ""
    return "".join(character for character in raw if character.isdigit())


def _us_ein_label(digits: str) -> str | None:
    """Format an EIN as XX-XXXXXXX; ProPublica stores EINs as integers."""
    if not digits:
        return None
    padded = digits.zfill(9)
    return f"{padded[:2]}-{padded[2:]}"


def _nonprofit_record(organization: dict[str, JsonValue]) -> dict[str, JsonValue]:
    digits = _us_ein_digits(organization.get("ein")) or _us_ein_digits(organization.get("strein"))
    ein = _us_ein_label(digits) or ""
    name = string_value(organization.get("name")) or "Unknown organization"
    address = string_value(organization.get("address"))
    zipcode = string_value(organization.get("zipcode"))
    if address and zipcode:
        address = f"{address}, {zipcode}"
    location = ", ".join(
        part
        for part in (
            string_value(organization.get("city")),
            string_value(organization.get("state")),
        )
        if part
    )
    industry = string_value(organization.get("ntee_code"))
    slug = digits.lstrip("0") or "0"
    return _record(
        record_id=slug,
        name=name,
        legal_name=name,
        registration_number=ein or None,
        jurisdiction="US",
        address=address,
        location=location or None,
        industry=industry,
        record_url=PROPUBLICA_RECORD_URL.format(ein=slug),
        identifiers={
            "ein": ein,
            "ntee": industry,
            "irs_subsection": string_value(organization.get("subsection_code")),
            "irs_ruling_date": string_value(organization.get("ruling_date")),
        },
    )


def _nonprofit_readable(value: JsonValue) -> bool:
    row = _obj(value)
    ein = _us_ein_digits(row.get("ein")) or _us_ein_digits(row.get("strein"))
    return bool(ein and _text(row, "name"))


def _propublica_has_none(payload: JsonValue) -> bool:
    """ProPublica's own statement that a search found nothing."""
    return (
        isinstance(payload, dict)
        and optional_int(payload.get("total_results")) == 0
        and not payload.get("organizations")
    )


def _nonprofit_filings(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Filings and their counts. A list that could not be read is null, never empty."""
    fields = (
        "tax_prd",
        "tax_prd_yr",
        "formtype",
        "pdf_url",
        "totrevenue",
        "totfuncexpns",
        "totassetsend",
    )
    listed = payload.get("filings_with_data")
    without_data = payload.get("filings_without_data")
    filings: list[JsonValue] = [
        {field: filing.get(field) for field in fields}
        for filing in _objects(listed)
        if _text(filing, "tax_prd") or _text(filing, "tax_prd_yr")
    ]
    readable = isinstance(listed, list) and (bool(filings) or not listed)
    data: dict[str, JsonValue] = {
        "filings": filings if readable else None,
        "filings_count": len(filings) if readable else None,
        "filings_without_data_count": (
            len(without_data) if isinstance(without_data, list) else None
        ),
    }
    if not readable or not isinstance(without_data, list):
        data["note"] = (
            "Some of the filings could not be read. A null here is not evidence that nothing "
            "was filed."
        )
    elif skipped := len(_items(listed)) - len(filings):
        data["note"] = f"{skipped} filings could not be read and were left out."
    return data


class ProPublicaNonprofitsAdapter(SourceAdapter):
    provider_id = "propublica-nonprofits"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"organizations.search", "organizations.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="ProPublica Nonprofit Explorer",
            description=(
                "Search U.S. IRS-registered tax-exempt organizations and read one by EIN, "
                "including filing history and financial totals."
            ),
            homepage="https://projects.propublica.org/nonprofits/",
            license=(
                "IRS Exempt Organizations public files (U.S. public data) served under "
                "ProPublica Nonprofit Explorer API terms"
            ),
            attribution="ProPublica Nonprofit Explorer",
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.search",
                    summary="Search U.S. tax-exempt organizations by name.",
                    input_model=NonprofitSearchOptions,
                ),
                CapabilityDescriptor(
                    id="organizations.get",
                    summary="Get one U.S. tax-exempt organization by EIN.",
                    input_model=NonprofitEinOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "organizations.search":
            return await self._search(cast(NonprofitSearchOptions, options))
        if capability_id == "organizations.get":
            return await self._get(cast(NonprofitEinOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: NonprofitSearchOptions) -> AdapterResult:
        params: dict[str, str | int] = {"q": options.query, "page": options.page}
        if options.state:
            params["state[id]"] = options.state.upper()
        result = await self._http.get(
            PROPUBLICA_SEARCH_URL, allowed_hosts=PROPUBLICA_HOSTS, params=params
        )
        # A 404 that itself gives a total of zero is an empty result, not a fault.
        says_json = result.text.lstrip().startswith("{")
        if result.status_code != 404 or not says_json or not _propublica_has_none(result.json()):
            ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ProPublica search response")
        listed = payload.get("organizations")
        total = optional_int(payload.get("total_results"))
        if not isinstance(listed, list) and not _propublica_has_none(payload):
            raise UpstreamError(
                "ProPublica search response has no list of organizations. The answer could not be "
                "read, so it is not evidence that nothing exists"
            )
        if not listed and total is not None and options.page * PROPUBLICA_PAGE_SIZE < total:
            raise UpstreamError(
                f"ProPublica search response lists no organizations but gives a total of {total}, "
                "so it is not evidence that nothing exists"
            )
        found = _items(listed)
        rows = [row for row in _objects(listed) if _nonprofit_readable(row)]
        if found and not rows:
            raise UpstreamError(
                "ProPublica organizations could not be read, so this is not evidence that "
                "nothing exists"
            )
        records, primitives, _ = _records_and_primitives(
            self.provider_id, list(rows), _nonprofit_record, context="ProPublica organizations"
        )
        next_cursor = str(options.page + 1) if len(found) == PROPUBLICA_PAGE_SIZE else None
        data: dict[str, JsonValue] = {"records": records, "count": len(records), "total": total}
        notes = []
        if skipped := len(found) - len(rows):
            notes.append(
                f"{skipped} of {len(found)} organizations could not be read and were left out."
            )
        names = Counter(str(_text(row, "name")).casefold() for row in rows)
        name, times = names.most_common(1)[0] if names else ("", 0)
        if times > 2:
            notes.append(
                f"{times} organizations here are called {name}. They are mostly local chapters, "
                "and the national group may be missing. nonprofit-filings filings.search takes "
                "the same name and puts the largest first, with its revenue."
            )
        if notes:
            data["note"] = " ".join(notes)
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            primitives=primitives,
        )

    async def _get(self, options: NonprofitEinOptions) -> AdapterResult:
        ein = options.ein.lstrip("0") or "0"
        result = await self._http.get(
            PROPUBLICA_ORG_URL.format(ein=ein), allowed_hosts=PROPUBLICA_HOSTS
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"U.S. exempt organization not found: EIN {ein}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ProPublica organization response")
        organization = _obj(payload.get("organization"))
        if (
            string_value(organization.get("name")) == "Unknown Organization"
            and organization.get("subsection_code") is None
        ):
            raise ResourceNotFound(f"U.S. exempt organization not found: EIN {ein}")
        if not _nonprofit_readable(organization):
            raise UpstreamError(
                "ProPublica organization response has no readable organization, so it is not "
                "evidence that nothing exists"
            )
        record = _nonprofit_record(organization)
        return AdapterResult(
            data={"record": record, **_nonprofit_filings(payload)},
            source_urls=[result.url],
            primitives=[_organization(self.provider_id, record)],
        )


# --------------------------------------------------------------------------- ROR


ROR_HOSTS = ("api.ror.org",)
ROR_ORGS_URL = "https://api.ror.org/v2/organizations"
ROR_PAGE_SIZE = 20


class RorSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=300, description="Organization name or keyword.")
    page: int = Field(default=1, ge=1, le=500, description="ROR returns 20 results per page.")
    country_code: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class RorOrgIdOptions(BaseModel, extra="forbid"):
    ror_id: str = Field(
        pattern=r"^(?:https://ror\.org/)?0[a-z0-9]{8}$",
        description="ROR ID, e.g. 052gg0110 or https://ror.org/052gg0110.",
    )


def _ror_name(names: list[dict[str, JsonValue]]) -> str | None:
    for wanted in ("ror_display", "label"):
        for name in names:
            if wanted in _items(name.get("types")):
                value = string_value(name.get("value"))
                if value:
                    return value
    return string_value(names[0].get("value")) if names else None


def _ror_record(item: dict[str, JsonValue]) -> dict[str, JsonValue]:
    raw_id = string_value(item.get("id")) or ""
    ror_id = raw_id.rstrip("/").rsplit("/", 1)[-1]
    names = _objects(item.get("names"))
    name = _ror_name(names) or ror_id
    locations = _objects(item.get("locations"))
    geo = _obj(locations[0].get("geonames_details")) if locations else {}
    links = _objects(item.get("links"))
    website = next(
        (
            value
            for value in (
                string_value(link.get("value"))
                for link in links
                if string_value(link.get("type")) == "website"
            )
            if value
        ),
        None,
    )
    types = [value for value in (string_value(kind) for kind in _items(item.get("types"))) if value]
    location = ", ".join(
        part
        for part in (
            _text(geo, "name"),
            _text(geo, "country_subdivision_name"),
            _text(geo, "country_name"),
        )
        if part
    )
    return _record(
        record_id=ror_id,
        name=name,
        registration_number=ror_id or None,
        jurisdiction=_text(geo, "country_code"),
        status=string_value(item.get("status")),
        location=location or None,
        website=website,
        record_url=f"https://ror.org/{ror_id}",
        identifiers={
            "ror": ror_id,
            "types": ",".join(types),
            "established": string_value(item.get("established")),
        },
    )


class RorAdapter(SourceAdapter):
    provider_id = "ror"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"organizations.search", "organizations.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Research Organization Registry (ROR)",
            description=(
                "Search the open Research Organization Registry and read one organization "
                "by ROR ID, with names, location, website, and organization types."
            ),
            homepage="https://ror.org",
            license="CC0 1.0",
            attribution="Research Organization Registry (ROR)",
            capabilities=(
                CapabilityDescriptor(
                    id="organizations.search",
                    summary="Search research organizations by name or keyword.",
                    input_model=RorSearchOptions,
                ),
                CapabilityDescriptor(
                    id="organizations.get",
                    summary="Get one research organization by ROR ID.",
                    input_model=RorOrgIdOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "organizations.search":
            return await self._search(cast(RorSearchOptions, options))
        if capability_id == "organizations.get":
            return await self._get(cast(RorOrgIdOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: RorSearchOptions) -> AdapterResult:
        params: dict[str, str | int] = {"query": options.query, "page": options.page}
        if options.country_code:
            params["filter"] = f"country.country_code:{options.country_code.upper()}"
        result = await self._http.get(ROR_ORGS_URL, allowed_hosts=ROR_HOSTS, params=params)
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ROR search response")
        reported_total = optional_int(payload.get("number_of_results"))
        rows = listed(
            payload.get("items"),
            context="ROR",
            total=reported_total,
            start=(options.page - 1) * ROR_PAGE_SIZE,
        )
        records, primitives, note = _records_and_primitives(
            self.provider_id, rows, _ror_record, context="ROR"
        )
        # ROR ranks by relevance; number_of_results counts term matches across the corpus,
        # so it is reported verbatim rather than as a deterministic result total.
        next_cursor = (
            str(options.page + 1) if len(rows) == ROR_PAGE_SIZE and options.page < 500 else None
        )
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                "reported_total": reported_total,
                **note,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor),
            primitives=primitives,
        )

    async def _get(self, options: RorOrgIdOptions) -> AdapterResult:
        ror_id = options.ror_id.rsplit("/", 1)[-1]
        result = await self._http.get(f"{ROR_ORGS_URL}/{ror_id}", allowed_hosts=ROR_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"ROR organization not found: {ror_id}")
        ensure_success(result, provider=self.provider_id)
        item = as_object(result.json(), context="ROR organization")
        record = _ror_record(identified(item, "id", context="the ROR record"))
        return AdapterResult(
            data={"record": record},
            source_urls=[result.url],
            primitives=[_organization(self.provider_id, record)],
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        BrregAdapter(http),
        FranceRechercheEntreprisesAdapter(http),
        ProPublicaNonprofitsAdapter(http),
        RorAdapter(http),
    ]
