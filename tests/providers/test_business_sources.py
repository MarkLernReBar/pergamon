from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.business_sources import (
    BrregAdapter,
    BrregOrgNumberOptions,
    BrregSearchOptions,
    FranceRechercheEntreprisesAdapter,
    FranceSearchOptions,
    NonprofitEinOptions,
    NonprofitSearchOptions,
    ProPublicaNonprofitsAdapter,
    RorAdapter,
    RorOrgIdOptions,
    build_adapters,
)

FRANCE_RESULT = {
    "siren": "180089047",
    "nom_complet": "INSTITUT NATIONAL DE RECHERCHE EN INFORMATIQUE ET EN AUTOMATIQUE",
    "nom_raison_sociale": "INSTITUT NATIONAL DE RECHERCHE EN INFORMATIQUE ET EN AUTOMATIQUE",
    "date_creation": "1967-01-01",
    "nature_juridique": "7210",
    "etat_administratif": "A",
    "activite_principale": "72.19Z",
    "tranche_effectif_salarie": "51",
    "dirigeants": [{"nom": "DUPONT", "prenoms": "JEAN", "qualite": "Président"}],
    "finances": {"2024": {"ca": 5000000, "resultat_net": 250000}},
    "siege": {
        "adresse": "1 RUE HONORE DAUMIER 78180 MONTIGNY-LE-BRETONNEUX",
        "code_postal": "78180",
        "libelle_commune": "MONTIGNY-LE-BRETONNEUX",
        "siret": "18008904700013",
    },
}

BRREG_ENTITY = {
    "organisasjonsnummer": "923609016",
    "navn": "EQUINOR ASA",
    "registreringsdatoEnhetsregisteret": "1995-03-12",
    "hjemmeside": "www.equinor.com",
    "antallAnsatte": 21500,
    "telefon": "+47 51 99 00 00",
    "epostadresse": "contact@equinor.example",
    "konkurs": False,
    "organisasjonsform": {"kode": "ASA", "beskrivelse": "Allmennaksjeselskap"},
    "naeringskode1": {"kode": "06.100", "beskrivelse": "Utvinning av råolje"},
    "forretningsadresse": {
        "adresse": ["Forusbeen 50"],
        "postnummer": "4035",
        "poststed": "STAVANGER",
        "kommune": "STAVANGER",
    },
}

PROPUBLICA_ORGANIZATION = {
    "ein": 131684331,
    "name": "Ford Foundation",
    "address": "320 E 43RD ST",
    "city": "New York",
    "state": "NY",
    "zipcode": "10017-4801",
    "subsection_code": 3,
    "ruling_date": "1960-09-01",
    "ntee_code": "T21",
}

ROR_ITEM = {
    "id": "https://ror.org/052gg0110",
    "names": [
        {"lang": "en", "types": ["alias"], "value": "Oxford University"},
        {"lang": "en", "types": ["ror_display", "label"], "value": "University of Oxford"},
    ],
    "status": "active",
    "established": 1096,
    "types": ["education", "funder"],
    "links": [
        {"type": "website", "value": "https://www.ox.ac.uk"},
        {"type": "wikipedia", "value": "http://en.wikipedia.org/wiki/University_of_Oxford"},
    ],
    "locations": [
        {
            "geonames_id": 2640729,
            "geonames_details": {
                "name": "Oxford",
                "country_code": "GB",
                "country_name": "United Kingdom",
                "country_subdivision_name": "England",
            },
        }
    ],
}


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_france_search_normalizes_and_pages(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "recherche-entreprises.api.gouv.fr"
        assert request.url.params["q"] == "inria"
        assert request.url.params["per_page"] == "1"
        assert request.url.params["page"] == "1"
        return httpx.Response(
            200,
            json={
                "results": [FRANCE_RESULT],
                "page": 1,
                "per_page": 1,
                "total_pages": 2,
                "total_results": 2,
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        FranceRechercheEntreprisesAdapter(http), "companies.search", {"query": "inria", "limit": 1}
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "180089047"
    assert record["jurisdiction"] == "FR"
    assert record["status"] == "active"
    assert record["location"] == "78180 MONTIGNY-LE-BRETONNEUX"
    assert record["record_url"].endswith("/180089047")
    assert record["identifiers"] == {
        "siren": "180089047",
        "siret": "18008904700013",
        "naf": "72.19Z",
    }
    assert record["employee_band"] == "51"
    assert record["dirigeants"] == [{"nom": "DUPONT", "prenoms": "JEAN", "qualite": "Président"}]
    assert record["finances"] == {"2024": {"ca": 5000000, "resultat_net": 250000}}
    assert result.page is not None
    assert result.page.next_cursor == "2"
    assert result.page.total == 2
    assert result.source_urls[0].startswith("https://recherche-entreprises.api.gouv.fr/search?")
    assert "q=inria" in result.source_urls[0]


async def test_france_search_reports_provenance(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"results": [], "page": 1, "per_page": 10, "total_pages": 0, "total_results": 0},
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        FranceRechercheEntreprisesAdapter(http), "companies.search", {"query": "zzzz"}
    )
    await http.close()

    assert result.data["records"] == []
    assert result.data["count"] == 0
    assert result.page.next_cursor is None
    assert result.source_urls[0].startswith("https://recherche-entreprises.api.gouv.fr/search?")
    assert "q=zzzz" in result.source_urls[0]


async def test_france_get_requires_exact_siren(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"] == "180089047"
        return httpx.Response(200, json={"results": [FRANCE_RESULT], "total_results": 1})

    http = _gateway(settings, handler)
    result = await call_adapter(
        FranceRechercheEntreprisesAdapter(http), "companies.get", {"siren": "180089047"}
    )
    await http.close()

    assert result.data["record"]["name"].startswith("INSTITUT NATIONAL")
    assert result.primitives[0].kind == "organization"
    assert result.primitives[0].jurisdiction == "FR"


async def test_france_get_rejects_absent_siren(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [FRANCE_RESULT], "total_results": 1})

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            FranceRechercheEntreprisesAdapter(http), "companies.get", {"siren": "999999999"}
        )
    await http.close()


def test_france_rejects_oversized_page() -> None:
    with pytest.raises(ValidationError):
        FranceSearchOptions(query="inria", limit=26)


async def test_brreg_search_pages_and_normalizes(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.brreg.no"
        assert request.url.params["navn"] == "equinor"
        assert request.url.params["size"] == "1"
        assert request.url.params["page"] == "0"
        return httpx.Response(
            200,
            json={
                "_embedded": {"enheter": [BRREG_ENTITY]},
                "page": {"number": 0, "size": 1, "totalElements": 2, "totalPages": 2},
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        BrregAdapter(http), "companies.search", {"name": "equinor", "limit": 1}
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "923609016"
    assert record["website"] == "https://www.equinor.com"
    assert record["status"] == "registered"
    assert record["address"] == "Forusbeen 50"
    assert record["location"] == "4035 STAVANGER, STAVANGER"
    assert record["legal_form"] == "Allmennaksjeselskap"
    assert record["employees"] == 21500
    assert record["phone"] == "+47 51 99 00 00"
    assert record["email"] == "contact@equinor.example"
    assert result.page.next_cursor == "1"
    assert result.primitives[0].website == "https://www.equinor.com"


async def test_brreg_search_handles_empty_results(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"page": {"number": 0, "size": 10, "totalElements": 0, "totalPages": 0}}
        )

    http = _gateway(settings, handler)
    result = await call_adapter(BrregAdapter(http), "companies.search", {"name": "no-such-firm"})
    await http.close()

    assert result.data["count"] == 0
    assert result.data["total"] == 0


async def test_brreg_get_reports_missing_entity(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/enhetsregisteret/api/enheter/999999999"
        return httpx.Response(404)

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            BrregAdapter(http), "companies.get", {"organisation_number": "999999999"}
        )
    await http.close()


async def test_brreg_get_marks_bankruptcy(settings) -> None:
    bankrupt = {**BRREG_ENTITY, "konkurs": True, "hjemmeside": None}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bankrupt)

    http = _gateway(settings, handler)
    result = await call_adapter(
        BrregAdapter(http), "companies.get", {"organisation_number": "923609016"}
    )
    await http.close()

    assert result.data["record"]["status"] == "bankrupt"
    assert result.data["record"]["website"] is None


def test_brreg_rejects_short_organisation_number() -> None:
    with pytest.raises(ValidationError):
        BrregOrgNumberOptions(organisation_number="92360901")


def test_brreg_search_rejects_zero_limit() -> None:
    with pytest.raises(ValidationError):
        BrregSearchOptions(name="equinor", limit=0)


async def test_propublica_search_filters_by_state(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "projects.propublica.org"
        assert request.url.params["q"] == "ford foundation"
        assert request.url.params["state[id]"] == "NY"
        assert request.url.params["page"] == "1"
        return httpx.Response(
            200,
            json={
                "total_results": 26,
                "organizations": [
                    {
                        "ein": 131684331,
                        "strein": "13-1684331",
                        "name": "Ford Foundation",
                        "city": "New York",
                        "state": "NY",
                        "ntee_code": "T21",
                        "subseccd": 3,
                    },
                    *[
                        {
                            "ein": 100000000 + index,
                            "name": f"Filler {index}",
                            "city": "New York",
                            "state": "NY",
                        }
                        for index in range(24)
                    ],
                ],
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        ProPublicaNonprofitsAdapter(http),
        "organizations.search",
        {"query": "ford foundation", "state": "ny", "page": 1},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["identifiers"]["ein"] == "13-1684331"
    assert record["jurisdiction"] == "US"
    assert record["location"] == "New York, NY"
    assert record["record_url"].endswith("/organizations/131684331")
    assert result.page.next_cursor == "2"


async def test_propublica_search_stops_when_page_is_short(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "total_results": 1,
                "organizations": [{"ein": 131684331, "name": "Ford Foundation"}],
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        ProPublicaNonprofitsAdapter(http), "organizations.search", {"query": "ford foundation"}
    )
    await http.close()

    assert result.page.next_cursor is None


async def test_propublica_get_normalizes_filings(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/organizations/131684331.json")
        return httpx.Response(
            200,
            json={
                "organization": PROPUBLICA_ORGANIZATION,
                "filings_with_data": [
                    {
                        "tax_prd_yr": 2024,
                        "formtype": 2,
                        "pdf_url": "https://example.test/990pf.pdf",
                        "totrevenue": 1147097733,
                        "extra_field": "dropped",
                    }
                ],
                "filings_without_data": [{"tax_prd_yr": 2003}],
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        ProPublicaNonprofitsAdapter(http), "organizations.get", {"ein": "131684331"}
    )
    await http.close()

    record = result.data["record"]
    assert record["address"] == "320 E 43RD ST, 10017-4801"
    assert record["registration_date"] is None
    assert record["identifiers"]["irs_ruling_date"] == "1960-09-01"
    assert result.data["filings"] == [
        {
            "tax_prd": None,
            "tax_prd_yr": 2024,
            "formtype": 2,
            "pdf_url": "https://example.test/990pf.pdf",
            "totrevenue": 1147097733,
            "totfuncexpns": None,
            "totassetsend": None,
        }
    ]
    assert result.data["filings_count"] == 1
    assert result.data["filings_without_data_count"] == 1


async def test_propublica_get_treats_placeholder_as_missing(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "organization": {
                    "ein": 999999999,
                    "name": "Unknown Organization",
                    "subsection_code": None,
                },
                "filings_with_data": [],
                "filings_without_data": [],
            },
        )

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            ProPublicaNonprofitsAdapter(http), "organizations.get", {"ein": "999999999"}
        )
    await http.close()


async def test_propublica_get_reports_upstream_404(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "Organization not found"})

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            ProPublicaNonprofitsAdapter(http), "organizations.get", {"ein": "381348997"}
        )
    await http.close()


def test_propublica_rejects_non_numeric_ein() -> None:
    with pytest.raises(ValidationError):
        NonprofitEinOptions(ein="EIN12345")


def test_propublica_rejects_long_state() -> None:
    with pytest.raises(ValidationError):
        NonprofitSearchOptions(query="ford", state="NYC")


async def test_ror_search_reports_raw_match_count(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.ror.org"
        assert request.url.params["query"] == "university of oxford"
        assert request.url.params["filter"] == "country.country_code:GB"
        assert request.url.params["page"] == "1"
        return httpx.Response(
            200, json={"number_of_results": 15961, "time_taken": 5, "items": [ROR_ITEM]}
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        RorAdapter(http),
        "organizations.search",
        {"query": "university of oxford", "country_code": "gb"},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "052gg0110"
    assert record["name"] == "University of Oxford"
    assert record["jurisdiction"] == "GB"
    assert record["website"] == "https://www.ox.ac.uk"
    assert record["location"] == "Oxford, England, United Kingdom"
    assert record["identifiers"]["types"] == "education,funder"
    assert result.data["reported_total"] == 15961
    assert result.page.next_cursor is None
    assert result.page.total is None


async def test_ror_search_continues_on_full_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"number_of_results": 25, "items": [ROR_ITEM] * 20})

    http = _gateway(settings, handler)
    result = await call_adapter(
        RorAdapter(http), "organizations.search", {"query": "oxford", "page": 2}
    )
    await http.close()

    assert result.page.next_cursor == "3"
    assert result.data["count"] == 20


async def test_ror_get_accepts_full_identifier(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/organizations/052gg0110"
        return httpx.Response(200, json=ROR_ITEM)

    http = _gateway(settings, handler)
    result = await call_adapter(
        RorAdapter(http), "organizations.get", {"ror_id": "https://ror.org/052gg0110"}
    )
    await http.close()

    assert result.data["record"]["record_url"] == "https://ror.org/052gg0110"
    assert result.primitives[0].identifiers["ror"] == "052gg0110"


async def test_ror_get_reports_invalid_identifier(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/organizations/0zzzzzzzz"
        return httpx.Response(404, json={"errors": ["'0zzzzzzzz' is not a valid ROR ID"]})

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(RorAdapter(http), "organizations.get", {"ror_id": "0zzzzzzzz"})
    await http.close()


def test_ror_rejects_malformed_identifier() -> None:
    with pytest.raises(ValidationError):
        RorOrgIdOptions(ror_id="ror.org/052gg0110")


def test_build_adapters_exposes_unique_registry_ids(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    ids = [adapter.provider_id for adapter in adapters]
    assert ids == [
        "brreg-enhetsregisteret",
        "fr-recherche-entreprises",
        "propublica-nonprofits",
        "ror",
    ]
    assert sum(len(adapter.descriptor.capabilities) for adapter in adapters) == 9
    assert all(adapter.primitive_capabilities() for adapter in adapters)


async def _propublica(settings, capability: str, options: dict[str, object], reply):
    http = _gateway(settings, lambda request: reply)
    try:
        return await call_adapter(ProPublicaNonprofitsAdapter(http), capability, options)
    finally:
        await http.close()


@pytest.mark.parametrize(
    "reply",
    [
        {"json": {}},
        {"json": {"total_results": 3}},
        {"json": {"total_results": 3, "organizations": []}},
        {"json": {"total_results": 1, "results": [PROPUBLICA_ORGANIZATION]}},
        {"json": {"total_results": 1, "organizations": [{"id": 7, "title": "Sample Fund"}]}},
        {"text": "<html><body>Checking your browser</body></html>"},
    ],
)
async def test_propublica_search_changed_answer_is_an_error(settings, reply) -> None:
    with pytest.raises(UpstreamError):
        await _propublica(
            settings, "organizations.search", {"query": "sample"}, httpx.Response(200, **reply)
        )


@pytest.mark.parametrize("status", [200, 404])
async def test_propublica_search_zero_total_stays_empty(settings, status) -> None:
    body = {"total_results": 0, "organizations": []}
    result = await _propublica(
        settings, "organizations.search", {"query": "sample"}, httpx.Response(status, json=body)
    )
    assert result.data == {"records": [], "count": 0, "total": 0}


@pytest.mark.parametrize("reply", [{"json": {"error": "Not Found"}}, {"text": "<html></html>"}])
async def test_propublica_search_other_404_is_an_error(settings, reply) -> None:
    with pytest.raises(UpstreamError):
        await _propublica(
            settings, "organizations.search", {"query": "sample"}, httpx.Response(404, **reply)
        )


async def test_propublica_search_keeps_good_rows_and_counts_the_rest(settings) -> None:
    body = {"total_results": 2, "organizations": [PROPUBLICA_ORGANIZATION, {"title": "Other"}]}
    result = await _propublica(
        settings, "organizations.search", {"query": "sample"}, httpx.Response(200, json=body)
    )
    assert result.data["count"] == 1
    assert result.data["note"].startswith("1 of 2 organizations could not be read")


async def test_propublica_search_says_when_local_chapters_share_the_name(settings) -> None:
    rows = [{"ein": 100000000 + n, "name": "Example Builders International"} for n in range(4)]
    body = {"total_results": 4, "organizations": rows}
    result = await _propublica(
        settings, "organizations.search", {"query": "sample"}, httpx.Response(200, json=body)
    )
    assert "4 organizations here are called example builders" in result.data["note"]
    assert "nonprofit-filings filings.search" in result.data["note"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"organization": None, "filings_with_data": [], "filings_without_data": []},
        {"organization": {"title": "X"}, "filings_with_data": [], "filings_without_data": []},
    ],
)
async def test_propublica_get_changed_answer_is_an_error(settings, body) -> None:
    with pytest.raises(UpstreamError):
        await _propublica(
            settings, "organizations.get", {"ein": "131684331"}, httpx.Response(200, json=body)
        )


@pytest.mark.parametrize(
    "filings",
    [{}, {"filings": []}, {"filings_with_data": [{"year": 2024}], "filings_without_data": []}],
)
async def test_propublica_unread_filings_are_null_not_empty(settings, filings) -> None:
    body = {"organization": PROPUBLICA_ORGANIZATION, **filings}
    result = await _propublica(
        settings, "organizations.get", {"ein": "131684331"}, httpx.Response(200, json=body)
    )
    assert result.data["record"]["name"] == "Ford Foundation"
    assert result.data["filings"] is None and result.data["filings_count"] is None
    assert "not evidence" in result.data["note"]


async def test_propublica_get_without_filings_stays_empty(settings) -> None:
    body = {
        "organization": PROPUBLICA_ORGANIZATION,
        "filings_with_data": [],
        "filings_without_data": [],
    }
    result = await _propublica(
        settings, "organizations.get", {"ein": "131684331"}, httpx.Response(200, json=body)
    )
    assert result.data["filings"] == [] and result.data["filings_count"] == 0
    assert result.data["filings_without_data_count"] == 0 and "note" not in result.data
