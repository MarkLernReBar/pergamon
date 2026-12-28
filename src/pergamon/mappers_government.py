from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from pydantic import JsonValue

from pergamon.errors import PrimitiveMappingError
from pergamon.primitive_utils import (
    PrimitiveMapperRegistry,
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
)
from pergamon.primitives import (
    Award,
    Document,
    Entity,
    Observation,
    Organization,
    Person,
    Primitive,
    Study,
)
from pergamon.resolution import normalize_cnpj
from pergamon.sec_filings import filing_primitive


def _require_dict(value: JsonValue | None, context: str) -> dict[str, JsonValue]:
    result = as_dict(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected object for {context}")
    return result


def _require_list(value: JsonValue | None, context: str) -> list[JsonValue]:
    result = as_list(value)
    if result is None:
        raise PrimitiveMappingError(f"Expected array for {context}")
    return result


def _clinical_study(provider: str, record: dict[str, JsonValue]) -> Study:
    protocol = _require_dict(record.get("protocolSection"), "ClinicalTrials protocol")
    identification = as_dict(protocol.get("identificationModule")) or {}
    status = as_dict(protocol.get("statusModule")) or {}
    design = as_dict(protocol.get("designModule")) or {}
    conditions = as_dict(protocol.get("conditionsModule")) or {}
    arms = as_dict(protocol.get("armsInterventionsModule")) or {}
    sponsors = as_dict(protocol.get("sponsorCollaboratorsModule")) or {}
    description = as_dict(protocol.get("descriptionModule")) or {}
    nct_id = string_value(identification.get("nctId"))
    title = (
        string_value(identification.get("briefTitle"))
        or string_value(identification.get("officialTitle"))
        or nct_id
        or "Untitled study"
    )
    phases = [
        value
        for value in (string_value(item) for item in as_list(design.get("phases")) or [])
        if value
    ]
    condition_values = [
        value
        for value in (string_value(item) for item in as_list(conditions.get("conditions")) or [])
        if value
    ]
    interventions: list[str] = []
    for item in as_list(arms.get("interventions")) or []:
        intervention = as_dict(item)
        if intervention:
            name = string_value(intervention.get("name"))
            if name:
                interventions.append(name)
    lead_sponsor = as_dict(sponsors.get("leadSponsor")) or {}
    start_struct = as_dict(status.get("startDateStruct")) or {}
    return Study(
        id=primitive_id(provider, nct_id or title),
        provider=provider,
        title=title,
        summary=string_value(description.get("briefSummary")),
        url=f"https://clinicaltrials.gov/study/{nct_id}" if nct_id else None,
        identifiers={"nct": nct_id} if nct_id else {},
        labels=phases,
        status=string_value(status.get("overallStatus")),
        phase=", ".join(phases) if phases else None,
        conditions=condition_values,
        interventions=interventions,
        sponsor=string_value(lead_sponsor.get("name")),
        start_date=parse_datetime(start_struct.get("date")),
        attributes=dict(record),
    )


def clinicaltrials_studies(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "ClinicalTrials data")
    if capability == "studies.get":
        return [
            _clinical_study(provider, _require_dict(payload.get("study"), "ClinicalTrials study"))
        ]
    studies = _require_list(payload.get("studies"), "ClinicalTrials studies")
    return [
        _clinical_study(provider, _require_dict(item, "ClinicalTrials study")) for item in studies
    ]


def openfda_records(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "openFDA data")
    results = _require_list(payload.get("results"), "openFDA results")
    category = string_value(options.get("category")) if isinstance(options, dict) else None
    if capability == "drug.labels.search":
        entity_type = "fda_drug_label"
    elif capability == "drug.ndc.search":
        entity_type = "fda_drug_ndc"
    elif capability == "device.510k.search":
        entity_type = "fda_device_510k"
    else:
        entity_type = f"fda_{category or 'drug'}_recall"
    primitives: list[Primitive] = []
    for item in results:
        record = _require_dict(item, "openFDA record")
        openfda = as_dict(record.get("openfda")) or {}
        brand_names = as_list(openfda.get("brand_name")) or []
        generic_names = as_list(openfda.get("generic_name")) or []
        if capability == "drug.ndc.search":
            title = (
                string_value(record.get("brand_name"))
                or string_value(record.get("generic_name"))
                or string_value(record.get("labeler_name"))
                or string_value(record.get("product_ndc"))
            )
        elif capability == "device.510k.search":
            title = (
                string_value(record.get("device_name"))
                or string_value(record.get("applicant"))
                or string_value(record.get("k_number"))
            )
        else:
            title = (
                (string_value(brand_names[0]) if brand_names else None)
                or (string_value(generic_names[0]) if generic_names else None)
                or string_value(record.get("reason_for_recall"))
                or string_value(record.get("id"))
                or string_value(record.get("recall_number"))
            )
        title = title or "FDA record"
        identifiers: dict[str, str] = {}
        for key in (
            "id",
            "set_id",
            "recall_number",
            "application_number",
            "product_ndc",
            "product_id",
            "k_number",
            "product_code",
        ):
            value = string_value(record.get(key))
            if value:
                identifiers[key] = value
        primitives.append(
            Entity(
                id=primitive_id(
                    provider,
                    identifiers.get("id")
                    or identifiers.get("set_id")
                    or identifiers.get("product_ndc")
                    or identifiers.get("k_number")
                    or identifiers.get("recall_number")
                    or title,
                ),
                provider=provider,
                title=title,
                name=title,
                entity_type=entity_type,
                summary=string_value(record.get("purpose"))
                or string_value(record.get("product_description"))
                or string_value(record.get("generic_name")),
                identifiers=identifiers,
                labels=[
                    value
                    for value in (
                        string_value(record.get("product_type")),
                        string_value(record.get("classification")),
                        string_value(record.get("decision_code")),
                    )
                    if value
                ],
                attributes=dict(record),
            )
        )
    return primitives


def _federal_document(provider: str, record: dict[str, JsonValue]) -> Document:
    document_number = string_value(record.get("document_number"))
    title = string_value(record.get("title")) or "Untitled Federal Register document"
    agencies = as_list(record.get("agencies")) or []
    authors: list[str] = []
    for agency_value in agencies:
        agency = as_dict(agency_value)
        if agency:
            name = string_value(agency.get("name"))
            if name:
                authors.append(name)
    return Document(
        id=primitive_id(provider, document_number or title),
        provider=provider,
        title=title,
        summary=string_value(record.get("abstract")),
        url=string_value(record.get("html_url")),
        identifiers={"federal_register_document": document_number} if document_number else {},
        document_type=string_value(record.get("type")),
        authors=authors,
        published_at=parse_datetime(record.get("publication_date")),
        content=string_value(record.get("raw_text_url")),
        attributes=dict(record),
    )


def federalregister_documents(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Federal Register data")
    if capability == "documents.get":
        return [
            _federal_document(
                provider, _require_dict(payload.get("document"), "Federal Register document")
            )
        ]
    documents = _require_list(payload.get("documents"), "Federal Register documents")
    return [
        _federal_document(provider, _require_dict(item, "Federal Register document"))
        for item in documents
    ]


def federalregister_agencies(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "Federal Register agencies")
    agencies = _require_list(payload.get("agencies"), "Federal Register agencies")
    primitives: list[Primitive] = []
    for item in agencies:
        agency = _require_dict(item, "Federal Register agency")
        name = string_value(agency.get("name")) or "Federal agency"
        agency_id = string_value(agency.get("id"))
        primitives.append(
            Organization(
                id=primitive_id(provider, agency_id or name),
                provider=provider,
                title=name,
                name=name,
                legal_name=string_value(agency.get("short_name")),
                description=string_value(agency.get("description")),
                url=string_value(agency.get("url")),
                identifiers={"federal_register_agency": agency_id} if agency_id else {},
                attributes=dict(agency),
            )
        )
    return primitives


def _award(provider: str, record: dict[str, JsonValue]) -> Award:
    award_id = string_value(record.get("Award ID")) or string_value(record.get("award_id"))
    award_id = award_id or string_value(record.get("piid"))
    generated_id = string_value(record.get("generated_internal_id")) or string_value(
        record.get("generated_unique_award_id")
    )
    party = as_dict(record.get("recipient")) or {}
    address = as_dict(party.get("location")) or {}
    period = as_dict(record.get("period_of_performance")) or {}
    agency_detail = as_dict(record.get("awarding_agency")) or {}
    top_agency = as_dict(agency_detail.get("toptier_agency")) or {}
    recipient = (
        string_value(record.get("Recipient Name"))
        or string_value(record.get("recipient_name"))
        or string_value(party.get("recipient_name"))
        or "Unknown recipient"
    )
    amount = record.get("Award Amount", record.get("total_obligation"))
    amount_value = (
        float(amount) if isinstance(amount, (int, float)) and not isinstance(amount, bool) else None
    )
    changed = string_value(period.get("last_modified_date"))
    agency = string_value(record.get("Awarding Agency")) or string_value(
        record.get("awarding_agency")
    )
    return Award(
        id=primitive_id(provider, award_id or generated_id or recipient),
        provider=provider,
        title=f"Award {award_id}" if award_id else f"Award to {recipient}",
        recipient_name=recipient,
        recipient_location=", ".join(
            v
            for k in (
                "address_line1",
                "address_line2",
                "address_line3",
                "city_name",
                "state_code",
                "zip5",
                "location_country_code",
            )
            if (v := string_value(address.get(k)))
        )
        or string_value(record.get("Recipient Location")),
        amount=amount_value,
        currency="USD",
        awarding_agency=agency or string_value(top_agency.get("name")),
        start_date=parse_datetime(
            record.get("Start Date")
            or record.get("period_of_performance_start_date")
            or period.get("start_date")
        ),
        end_date=parse_datetime(
            record.get("End Date")
            or record.get("period_of_performance_current_end_date")
            or period.get("end_date")
        ),
        url=f"https://www.usaspending.gov/award/{generated_id}" if generated_id else None,
        identifiers={
            key: value
            for key, value in {
                "award_id": award_id,
                "generated_internal_id": generated_id,
                "recipient_uei": string_value(party.get("recipient_uei"))
                or string_value(record.get("Recipient UEI")),
            }.items()
            if value
        },
        attributes={**record, **({"last_modified_date": changed} if changed else {})},
    )


def usaspending_awards(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "USAspending data")
    if capability == "awards.get":
        award = _award(provider, _require_dict(payload.get("award"), "USAspending award"))
        if changes := as_list(payload.get("modifications")):
            award.attributes["modifications"] = changes
        return [award]
    awards = _require_list(payload.get("awards"), "USAspending awards")
    return [_award(provider, _require_dict(item, "USAspending award")) for item in awards]


def _npi_primitives(provider: str, record: dict[str, JsonValue]) -> Primitive:
    number = string_value(record.get("number"))
    basic = as_dict(record.get("basic")) or {}
    taxonomies = as_list(record.get("taxonomies")) or []
    addresses = as_list(record.get("addresses")) or []
    taxonomy_labels: list[str] = []
    for taxonomy_value in taxonomies:
        taxonomy = as_dict(taxonomy_value)
        if taxonomy:
            desc = string_value(taxonomy.get("desc"))
            if desc:
                taxonomy_labels.append(desc)
    address = as_dict(addresses[0]) if addresses else {}
    location_parts = [
        string_value(address.get("city")) if address else None,
        string_value(address.get("state")) if address else None,
        string_value(address.get("postal_code")) if address else None,
    ]
    location = ", ".join(part for part in location_parts if part)
    if record.get("enumeration_type") == "NPI-1":
        first_name = string_value(basic.get("first_name"))
        last_name = string_value(basic.get("last_name"))
        name = " ".join(part for part in (first_name, last_name) if part) or number or "Provider"
        return Person(
            id=primitive_id(provider, number or name),
            provider=provider,
            title=name,
            name=name,
            given_name=first_name,
            family_name=last_name,
            roles=taxonomy_labels,
            identifiers={"npi": number} if number else {},
            labels=taxonomy_labels,
            attributes=dict(record),
        )
    name = string_value(basic.get("organization_name")) or number or "Organization"
    return Organization(
        id=primitive_id(provider, number or name),
        provider=provider,
        title=name,
        name=name,
        legal_name=name,
        industry=taxonomy_labels[0] if taxonomy_labels else None,
        location=location or None,
        identifiers={"npi": number} if number else {},
        labels=taxonomy_labels,
        attributes=dict(record),
    )


def npi_providers(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "NPI data")
    if capability == "providers.get":
        record = payload.get("provider")
        return [_npi_primitives(provider, _require_dict(record, "NPI provider"))]
    results = _require_list(payload.get("results"), "NPI results")
    return [_npi_primitives(provider, _require_dict(item, "NPI provider")) for item in results]


def sec_company(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "SEC company data")
    company = _require_dict(payload.get("company"), "SEC company")
    name = string_value(company.get("name")) or "SEC registrant"
    cik = string_value(company.get("cik"))
    tickers = [
        value
        for value in (string_value(item) for item in as_list(company.get("tickers")) or [])
        if value
    ]
    exchanges = [
        value
        for value in (string_value(item) for item in as_list(company.get("exchanges")) or [])
        if value
    ]
    sic_description = string_value(company.get("sicDescription"))
    return [
        Organization(
            id=primitive_id(provider, cik or name),
            provider=provider,
            title=name,
            name=name,
            legal_name=name,
            industry=sic_description,
            website=string_value(company.get("website")),
            identifiers={
                key: value
                for key, value in {
                    "cik": cik,
                    "ticker": tickers[0] if tickers else None,
                    "exchange": exchanges[0] if exchanges else None,
                }.items()
                if value
            },
            labels=[value for value in (sic_description, *tickers, *exchanges) if value],
            attributes=dict(company),
        )
    ]


def sec_filings(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "SEC filings data")
    company = as_dict(payload.get("company")) or {}
    tickers = [
        value
        for value in (string_value(item) for item in as_list(company.get("tickers")) or [])
        if value
    ]
    filings = _require_list(payload.get("filings"), "SEC filings")
    return [
        filing_primitive(provider, _require_dict(item, "SEC filing"), tickers=tickers)
        for item in filings
    ]


def worldbank_observations(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "World Bank data")
    observations = _require_list(payload.get("observations"), "World Bank observations")
    indicator = as_dict(payload.get("indicator")) or {}
    country = as_dict(payload.get("country")) or {}
    indicator_id = (
        string_value(indicator.get("id"))
        or string_value(payload.get("indicator"))
        or string_value(options.get("indicator"))
    )
    if not indicator_id:
        raise PrimitiveMappingError("World Bank response did not identify the series")
    indicator_name = string_value(indicator.get("value")) or indicator_id
    country_name = string_value(country.get("value")) or string_value(payload.get("country"))
    primitives: list[Primitive] = []
    for item in observations:
        observation = _require_dict(item, "World Bank observation")
        date = string_value(observation.get("date"))
        value = observation.get("value")
        primitives.append(
            Observation(
                id=primitive_id(provider, indicator_id, country_name, date),
                provider=provider,
                title=f"{indicator_name} — {country_name or 'country'} ({date or 'unknown'})",
                metric=indicator_id,
                value=value,
                observed_at=parse_datetime(date),
                dimensions={
                    "country": country_name,
                    "indicator": indicator_name,
                },
                identifiers={"indicator": indicator_id},
                attributes=dict(observation),
            )
        )
    return primitives


def worldbank_countries(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "World Bank countries")
    countries = _require_list(payload.get("country"), "World Bank countries")
    primitives: list[Primitive] = []
    for item in countries:
        country = _require_dict(item, "World Bank country")
        name = string_value(country.get("name")) or "Country"
        country_id = string_value(country.get("id"))
        primitives.append(
            Entity(
                id=primitive_id(provider, country_id or name),
                provider=provider,
                title=name,
                name=name,
                entity_type="country",
                summary=string_value(country.get("capitalCity")),
                identifiers={"iso": country_id} if country_id else {},
                attributes=dict(country),
            )
        )
    return primitives


def worldbank_indicators(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "World Bank indicators")
    indicators = _require_list(payload.get("indicator"), "World Bank indicators")
    primitives: list[Primitive] = []
    for item in indicators:
        indicator = _require_dict(item, "World Bank indicator")
        name = string_value(indicator.get("name")) or "Indicator"
        indicator_id = string_value(indicator.get("id"))
        primitives.append(
            Entity(
                id=primitive_id(provider, indicator_id or name),
                provider=provider,
                title=name,
                name=name,
                entity_type="world_bank_indicator",
                summary=string_value(indicator.get("source"))
                or string_value(indicator.get("sourceNote")),
                identifiers={"indicator": indicator_id} if indicator_id else {},
                attributes=dict(indicator),
            )
        )
    return primitives


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _mod11(digits: str) -> bool:
    weights = (3, 2, 7, 6, 5, 4, 3, 2)
    remainder = sum(int(char) * weight for char, weight in zip(digits, weights, strict=False)) % 11
    check = 0 if remainder == 0 else 11 - remainder
    return check != 10 and check == int(digits[8])


# GLEIF registration authority codes whose "registeredAs" is the number the national register
# itself publishes. The code, not the jurisdiction, says which register issued the number.
_REGISTERED_AS: dict[str, tuple[str, str, Callable[[str], bool]]] = {
    "RA000189": ("FR", "siren", _luhn),
    "RA000192": ("FR", "siren", _luhn),  # Infogreffe, Registre du commerce et des sociétés
    "RA000473": ("NO", "organisation_number", _mod11),
}


def _gleif_organization(provider: str, record: dict[str, JsonValue]) -> Organization:
    attributes = as_dict(record.get("attributes")) or {}
    lei = string_value(attributes.get("lei")) or string_value(record.get("id"))
    entity = as_dict(attributes.get("entity")) or {}
    legal_name_record = as_dict(entity.get("legalName")) or {}
    name = string_value(legal_name_record.get("name")) or lei or "Legal entity"

    def address_text(field: str) -> str | None:
        address = as_dict(entity.get(field)) or {}
        values = [
            *(as_list(address.get("addressLines")) or []),
            *(address.get(k) for k in ("city", "region", "country", "postalCode")),
        ]
        return ", ".join(part for v in values if (part := string_value(v))) or None

    aliases = [
        name_value
        for entry in as_list(entity.get("otherNames")) or []
        if (other := as_dict(entry))
        and other.get("type") == "ALTERNATIVE_LANGUAGE_LEGAL_NAME"
        and (name_value := string_value(other.get("name")))
    ]
    fields = dict(record)
    if aliases:
        fields["alternative_legal_names"] = [*aliases]
    registration = as_dict(attributes.get("registration")) or {}
    status = string_value(entity.get("status"))
    # A branch carries the name of its head office, and an active entity can have a lapsed LEI.
    for key, value in {
        "entity_category": entity.get("category"),
        "entity_status": status,
        "registration_status": registration.get("status"),
        "last_updated": registration.get("lastUpdateDate"),
    }.items():
        if text := string_value(value):
            fields[key] = text
    if "head-office" in (as_dict(record.get("relationships")) or {}):
        fields["has_head_office_record"] = True
    jurisdiction = string_value(entity.get("jurisdiction"))
    identifiers = {"lei": lei} if lei else {}
    registration_number = string_value(entity.get("registeredAs"))
    if registration_number and jurisdiction == "BR":
        if cnpj := normalize_cnpj(registration_number):
            identifiers["cnpj"] = cnpj
    authority = as_dict(entity.get("registeredAt")) or {}
    issuer = _REGISTERED_AS.get(string_value(authority.get("id")) or "")
    if registration_number and issuer and jurisdiction == issuer[0]:
        digits = re.sub(r"[\s.]", "", registration_number)
        if len(digits) == 9 and digits.isdigit() and issuer[2](digits):
            identifiers[issuer[1]] = digits
    return Organization(
        id=primitive_id(provider, lei or name),
        provider=provider,
        title=name,
        name=name,
        legal_name=name,
        location=address_text("legalAddress"),
        headquarters=address_text("headquartersAddress"),
        jurisdiction=jurisdiction,
        url=f"https://api.gleif.org/api/v1/lei-records/{lei}" if lei else None,
        identifiers=identifiers,
        labels=[value for value in (status, jurisdiction) if value],
        published_at=parse_datetime(registration.get("initialRegistrationDate")),
        updated_at=parse_datetime(registration.get("lastUpdateDate")),
        attributes=fields,
    )


def gleif_records(
    provider: str, capability: str, data: JsonValue, options: Mapping[str, JsonValue]
) -> list[Primitive]:
    payload = _require_dict(data, "GLEIF data")
    if capability == "lei-records.get":
        return [_gleif_organization(provider, _require_dict(payload.get("record"), "GLEIF record"))]
    records = _require_list(payload.get("records"), "GLEIF records")
    return [_gleif_organization(provider, _require_dict(item, "GLEIF record")) for item in records]


def register(registry: PrimitiveMapperRegistry) -> None:
    registry.register("clinicaltrials", "studies.search", clinicaltrials_studies)
    registry.register("clinicaltrials", "studies.get", clinicaltrials_studies)
    registry.register("openfda", "drug.labels.search", openfda_records)
    registry.register("openfda", "recalls.search", openfda_records)
    registry.register("openfda", "drug.ndc.search", openfda_records)
    registry.register("openfda", "device.510k.search", openfda_records)
    registry.register("federalregister", "documents.search", federalregister_documents)
    registry.register("federalregister", "documents.get", federalregister_documents)
    registry.register("federalregister", "agencies.list", federalregister_agencies)
    registry.register("usaspending", "awards.search", usaspending_awards)
    registry.register("usaspending", "awards.get", usaspending_awards)
    registry.register("npi", "providers.search", npi_providers)
    registry.register("npi", "providers.get", npi_providers)
    registry.register("sec", "companies.get", sec_company)
    registry.register("sec", "filings.search", sec_filings)
    registry.register("worldbank", "indicators.series", worldbank_observations)
    registry.register("worldbank", "countries.list", worldbank_countries)
    registry.register("worldbank", "indicators.list", worldbank_indicators)
    registry.register("gleif", "lei-records.search", gleif_records)
    registry.register("gleif", "lei-records.get", gleif_records)
