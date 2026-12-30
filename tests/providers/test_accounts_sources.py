from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.accounts_sources import (
    BrasilApiAdapter,
    FindThatCharityAdapter,
    FinraBrokerCheckAdapter,
    PrhAdapter,
    ViesAdapter,
    build_adapters,
)

BRASIL_CNPJ = {
    "cnpj": "00000000000191",
    "razao_social": "BANCO DO BRASIL SA",
    "data_inicio_atividade": "1966-08-01",
    "cnae_fiscal": 6422100,
    "cnae_fiscal_descricao": "Bancos múltiplos, com carteira comercial",
    "natureza_juridica": "Sociedade de Economia Mista",
    "descricao_situacao_cadastral": "ATIVA",
    "descricao_tipo_de_logradouro": "QUADRA",
    "logradouro": "SAUN QUADRA 5 BLOCO B",
    "numero": "SN",
    "bairro": "ASA NORTE",
    "municipio": "BRASILIA",
    "uf": "DF",
    "cep": "70040912",
    "qsa": [{"nome_socio": "ALAN CARLOS GUEDES DE OLIVEIRA"}],
}

PRH_COMPANY = {
    "businessId": {"value": "0100002-9", "registrationDate": "1978-03-15"},
    "names": [
        {"name": "Artjärven Metalli Oy", "endDate": "2005-12-19"},
        {"name": "Uusi Metalli Oy"},
    ],
    "companyForms": [
        {
            "descriptions": [
                {"languageCode": "1", "description": "Osakeyhtiö"},
                {"languageCode": "3", "description": "Limited company"},
            ]
        }
    ],
    "companySituations": [],
    "mainBusinessLine": {
        "type": "29120",
        "descriptions": [
            {"languageCode": "1", "description": "Pumppujen ja kompressorien valmistus"},
            {"languageCode": "3", "description": "Manufacture of pumps and compressors"},
        ],
    },
    "addresses": [
        {"street": "Mekaniikkatie 4", "postCode": "16710", "city": "ARTJÄRVEN KIRKKOKYLÄ"}
    ],
    "tradeRegisterStatus": "R",
}

FINRA_HIT = {
    "_source": {
        "firm_source_id": "117534",
        "firm_name": "GOLDMAN LANCASTER, INC.",
        "firm_ia_scope": "ACTIVE",
        "firm_ia_address_details": (
            '{"officeAddress": {"streetAddress1": "1 MAIN ST", "city": "VASHON", '
            '"state": "WA", "country": "United States"}}'
        ),
    }
}

FINDTHATCHARITY_ORG = {
    "id": "GB-CHC-202918",
    "name": "OXFAM",
    "charityNumber": "202918",
    "companyNumber": "00612172",
    "dateRegistered": "1948-04-15",
    "active": True,
    "url": "https://www.oxfam.org.uk",
    "organisationTypePrimary": "Registered Charity",
}

VIES_VALID = {
    "isValid": True,
    "userError": "VALID",
    "name": "GOOGLE IRELAND LIMITED",
    "address": "3RD FLOOR, GORDON HOUSE, BARROW STREET, DUBLIN 4",
}


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def _run(adapter, capability: str, options: dict[str, object], settings, handler):
    http = _gateway(settings, handler)
    try:
        return await call_adapter(adapter(http), capability, options)
    finally:
        await http.close()


async def test_build_adapters_lists_all_providers(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    await http.close()
    assert [adapter.provider_id for adapter in adapters] == [
        "brasilapi",
        "finland-prh",
        "finra-brokercheck",
        "eu-vies",
        "uk-findthatcharity",
    ]


async def test_brasilapi_get_maps_receita_record(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "brasilapi.com.br"
        assert request.url.path == "/api/cnpj/v1/00000000000191"
        return httpx.Response(200, json=BRASIL_CNPJ)

    result = await _run(
        BrasilApiAdapter, "companies.get", {"cnpj": "00000000000191"}, settings, handler
    )

    record = result.data["record"]
    assert record["id"] == "00000000000191"
    assert record["name"] == "BANCO DO BRASIL SA"
    assert record["jurisdiction"] == "BR"
    assert record["status"] == "ATIVA"
    assert record["industry"] == "Bancos múltiplos, com carteira comercial"
    assert record["location"] == "BRASILIA, DF"
    assert record["identifiers"] == {"cnpj": "00000000000191", "cnae": "6422100"}
    assert record["partners"] == [{"name": "ALAN CARLOS GUEDES DE OLIVEIRA"}]
    assert result.primitives[0].attributes["partners"] == [
        {"name": "ALAN CARLOS GUEDES DE OLIVEIRA"}
    ]
    assert result.primitives[0].provider == "brasilapi"
    assert result.source_urls[0].startswith("https://brasilapi.com.br/api/cnpj/v1/")


async def test_brasilapi_unknown_cnpj_raises_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "CNPJ inválido"})

    with pytest.raises(ResourceNotFound):
        await _run(BrasilApiAdapter, "companies.get", {"cnpj": "11111111000100"}, settings, handler)


async def test_brasilapi_rejects_malformed_cnpj(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request expected")

    with pytest.raises(ValidationError):
        await _run(BrasilApiAdapter, "companies.get", {"cnpj": "12345"}, settings, handler)


async def test_prh_search_prefers_current_english_details(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "avoindata.prh.fi"
        assert request.url.params["name"] == "nokia"
        return httpx.Response(
            200, json={"totalResults": 995, "companies": [PRH_COMPANY for _ in range(3)]}
        )

    result = await _run(
        PrhAdapter, "companies.search", {"name": "nokia", "limit": 2}, settings, handler
    )

    assert result.data["count"] == 2
    record = result.data["records"][0]
    assert record["id"] == "0100002-9"
    assert record["name"] == "Uusi Metalli Oy"
    assert record["legal_form"] == "Limited company"
    assert record["industry"] == "Manufacture of pumps and compressors"
    assert record["status"] == "R"
    assert record["identifiers"] == {"business_id": "0100002-9", "industry_code": "29120"}
    assert result.page is not None
    assert result.page.total == 995
    assert result.page.next_cursor is None


async def test_prh_search_returns_empty_for_no_matches(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"totalResults": 0, "companies": []})

    result = await _run(PrhAdapter, "companies.search", {"name": "zzzznope"}, settings, handler)
    assert result.data == {"records": [], "count": 0, "reported_total": 0}
    assert result.primitives == []


async def test_prh_rejects_blank_name(settings) -> None:
    with pytest.raises(ValidationError):
        await _run(
            PrhAdapter, "companies.search", {"name": ""}, settings, lambda r: httpx.Response(200)
        )


async def test_finra_search_maps_firm_scope_and_location(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.brokercheck.finra.org"
        assert request.url.params["query"] == "goldman"
        assert request.url.params["nrows"] == "1"
        assert request.url.params["start"] == "0"
        return httpx.Response(
            200, json={"hits": {"total": 39, "hits": [FINRA_HIT for _ in range(1)]}}
        )

    result = await _run(
        FinraBrokerCheckAdapter,
        "companies.search",
        {"query": "goldman", "limit": 1},
        settings,
        handler,
    )

    record = result.data["records"][0]
    assert record["id"] == "117534"
    assert record["name"] == "GOLDMAN LANCASTER, INC."
    assert record["status"] == "active"
    assert record["address"] == "1 MAIN ST, VASHON, WA"
    assert record["location"] == "VASHON, WA"
    assert record["record_url"] == "https://brokercheck.finra.org/firm/117534"
    assert result.page is not None
    assert result.page.next_cursor == "1"
    assert result.page.total == 39


async def test_finra_search_last_page_has_no_cursor(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["start"] == "10"
        return httpx.Response(200, json={"hits": {"total": 10, "hits": [FINRA_HIT]}})

    result = await _run(
        FinraBrokerCheckAdapter,
        "companies.search",
        {"query": "goldman", "limit": 10, "page": 1},
        settings,
        handler,
    )
    assert result.page is not None
    assert result.page.next_cursor is None
    assert result.data["count"] == 1


async def test_finra_rejects_unknown_capability(settings) -> None:
    from pergamon.errors import UpstreamError
    from pergamon.providers.accounts_sources import FinraSearchOptions

    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapter = FinraBrokerCheckAdapter(http)
    try:
        with pytest.raises(UpstreamError):
            await adapter.execute("companies.get", FinraSearchOptions(query="x"), request_id="test")
    finally:
        await http.close()


async def test_vies_valid_vat_returns_registered_trader(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "ec.europa.eu"
        assert request.url.path == "/taxation_customs/vies/rest-api/ms/IE/vat/6388047V"
        return httpx.Response(200, json=VIES_VALID)

    result = await _run(
        ViesAdapter,
        "companies.vat_check",
        {"country_code": "IE", "vat_number": "6388047V"},
        settings,
        handler,
    )

    assert result.data["valid"] is True
    record = result.data["record"]
    assert record["name"] == "GOOGLE IRELAND LIMITED"
    assert record["status"] == "valid"
    assert record["identifiers"] == {"vat": "IE6388047V"}
    assert result.primitives[0].identifiers == {"vat": "IE6388047V"}


async def test_vies_invalid_vat_is_a_result_not_an_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"isValid": False, "userError": "INVALID"})

    result = await _run(
        ViesAdapter,
        "companies.vat_check",
        {"country_code": "DE", "vat_number": "123456789"},
        settings,
        handler,
    )
    assert result.data["valid"] is False
    assert result.data["record"]["status"] == "invalid"
    assert result.data["record"]["name"] == "VAT DE123456789"


async def test_vies_unreachable_member_state_raises_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "Invalid country code"})

    with pytest.raises(ResourceNotFound):
        await _run(
            ViesAdapter,
            "companies.vat_check",
            {"country_code": "ZZ", "vat_number": "123456789"},
            settings,
            handler,
        )


async def test_vies_rejects_lowercase_country(settings) -> None:
    with pytest.raises(ValidationError):
        await _run(
            ViesAdapter,
            "companies.vat_check",
            {"country_code": "ie", "vat_number": "6388047V"},
            settings,
            lambda r: httpx.Response(200),
        )


async def test_findthatcharity_get_maps_charity_record(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "findthatcharity.uk"
        assert request.url.path == "/orgid/GB-CHC-202918.json"
        return httpx.Response(200, json=FINDTHATCHARITY_ORG)

    result = await _run(
        FindThatCharityAdapter, "organizations.get", {"orgid": "GB-CHC-202918"}, settings, handler
    )

    record = result.data["record"]
    assert record["id"] == "GB-CHC-202918"
    assert record["name"] == "OXFAM"
    assert record["status"] == "active"
    assert record["legal_form"] == "Registered Charity"
    assert record["website"] == "https://www.oxfam.org.uk"
    assert record["identifiers"] == {"charity_number": "202918", "company_number": "00612172"}
    assert result.primitives[0].jurisdiction == "GB"


async def test_findthatcharity_unknown_orgid_raises_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not found")

    with pytest.raises(ResourceNotFound):
        await _run(
            FindThatCharityAdapter,
            "organizations.get",
            {"orgid": "GB-CHC-0000001"},
            settings,
            handler,
        )


async def test_findthatcharity_rejects_company_orgids(settings) -> None:
    with pytest.raises(ValidationError):
        await _run(
            FindThatCharityAdapter,
            "organizations.get",
            {"orgid": "GB-COH-08517386"},
            settings,
            lambda r: httpx.Response(200),
        )


async def test_vies_failure_cannot_be_reported_as_invalid_vat(settings):
    from pergamon.errors import UpstreamError

    with pytest.raises(UpstreamError):
        await _run(
            ViesAdapter,
            "companies.vat_check",
            {"country_code": "IE", "vat_number": "6388047V"},
            settings,
            lambda _: httpx.Response(200, json={"userError": "MS_UNAVAILABLE"}),
        )


async def test_charity_candidates_only_include_eligible_ids_without_implying_status(settings):
    import json

    def respond(request):
        queries = json.loads(request.url.params["queries"])
        assert queries == {"q0": {"query": "Local Aid", "limit": 5, "type": "registered-charity"}}
        assert request.url.host == "findthatcharity.uk" and request.url.path == "/reconcile"
        match = {"id": "GB-CHC-123456", "name": "Local Aid (GB-CHC-123456)", "match": True}
        return httpx.Response(
            200,
            json={
                "q0": {
                    "result": [
                        match,
                        {**match, "id": "GB-COH-123456"},
                        match,
                    ]
                }
            },
        )

    result = await _run(
        FindThatCharityAdapter, "organizations.search", {"query": "Local Aid"}, settings, respond
    )
    assert result.data["count"] == 1
    assert result.primitives[0].title == "Local Aid"
    assert result.primitives[0].identifiers["charity_number"] == "123456"
    assert "status" not in result.primitives[0].attributes
    assert "suggestions" in result.data["limitations"]


async def test_invalid_charity_response_is_not_empty_success(settings):
    from pergamon.errors import UpstreamError

    with pytest.raises(UpstreamError):
        await _run(
            FindThatCharityAdapter,
            "organizations.search",
            {"query": "ABC"},
            settings,
            lambda request: httpx.Response(200, json={"message": "unavailable"}),
        )


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"hits": None},
        {"hits": None, "errorCode": 5},
        {"errorCode": 0},
        {"hits": [FINRA_HIT]},
        {"hits": {"total": 2}},
        {"hits": {"total": 2, "hits": []}},
        {"hits": {"total": 2, "results": [FINRA_HIT]}},
        {"hits": {"total": 1, "hits": [{"source": FINRA_HIT["_source"]}]}},
        {"hits": {"total": 1, "hits": [{"_source": {"id": "7", "name": "SAMPLE FIRM"}}]}},
        "<html><body>Access denied</body></html>",
    ],
)
async def test_finra_changed_answer_is_an_error(settings, body) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    with pytest.raises(UpstreamError):
        await _run(
            FinraBrokerCheckAdapter, "companies.search", {"query": "sample"}, settings, handler
        )


@pytest.mark.parametrize("hits", [{"total": 0, "hits": []}, {"total": 0, "hits": None}])
async def test_finra_zero_total_stays_empty(settings, hits) -> None:
    result = await _run(
        FinraBrokerCheckAdapter,
        "companies.search",
        {"query": "sample"},
        settings,
        lambda request: httpx.Response(200, json={"hits": hits}),
    )
    assert result.data == {"records": [], "count": 0, "total": 0}


async def test_finra_null_hits_with_a_success_code_stay_empty(settings) -> None:
    result = await _run(
        FinraBrokerCheckAdapter,
        "companies.search",
        {"query": "sample"},
        settings,
        lambda request: httpx.Response(200, json={"errorCode": 0, "hits": None}),
    )
    assert result.data == {"records": [], "count": 0, "total": None}


async def test_finra_keeps_good_firms_and_counts_the_rest(settings) -> None:
    hits = {"total": 2, "hits": [FINRA_HIT, {"_source": {"name": "OTHER"}}]}
    result = await _run(
        FinraBrokerCheckAdapter,
        "companies.search",
        {"query": "sample"},
        settings,
        lambda request: httpx.Response(200, json={"hits": hits}),
    )
    assert result.data["count"] == 1
    assert result.data["note"].startswith("1 of 2 firms could not be read")
