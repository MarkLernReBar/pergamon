from __future__ import annotations

import json

import httpx
import pytest

from pergamon.errors import ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.providers.government import (
    ClinicalTrialsAdapter,
    FederalRegisterAdapter,
    NPIAdapter,
    NPISearchOptions,
    OpenFDAAdapter,
    OpenFDAEndpointOptions,
    OpenFDALabelsOptions,
    SECAdapter,
    SECCompanyOptions,
    StudyGetOptions,
    USAspendingAdapter,
    USAspendingSearchOptions,
)


async def test_clinicaltrials_get_normalizes_nct_id(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v2/studies/NCT01234567"
        return httpx.Response(200, json={"protocolSection": {"identificationModule": {}}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await ClinicalTrialsAdapter(http).execute(
        "studies.get",
        StudyGetOptions(nct_id="nct01234567"),
        request_id="test",
    )
    await http.close()
    assert "protocolSection" in result.data["study"]


async def test_openfda_labels_uses_optional_key(settings) -> None:
    configured = settings.model_copy(update={"openfda_api_key": "secret"})

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["api_key"] == "secret"
        assert request.url.params["search"] == "aspirin"
        return httpx.Response(
            200,
            json={"meta": {"results": {"total": 1}}, "results": [{"id": "label-1"}]},
        )

    http = HttpGateway(configured, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await OpenFDAAdapter(configured, http).execute(
        "drug.labels.search",
        OpenFDALabelsOptions(search="aspirin", limit=1),
        request_id="test",
    )
    await http.close()
    assert result.data["results"] == [{"id": "label-1"}]


async def test_federalregister_agencies_allows_empty_options(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/agencies.json"
        return httpx.Response(200, json=[{"id": 1, "name": "Agency"}])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = FederalRegisterAdapter(http)
    capability = adapter.capability("agencies.list")
    assert capability.input_model.model_json_schema()["properties"] == {}
    result = await adapter.execute("agencies.list", capability.input_model(), request_id="test")
    await http.close()
    assert result.data["count"] == 1


async def test_usaspending_search_posts_typed_filters(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["filters"]["keywords"] == ["broadband"]
        assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]
        assert body["limit"] == 1
        return httpx.Response(
            200,
            json={
                "results": [{"Award ID": "A-1"}],
                "page_metadata": {"total": 1, "hasNext": False},
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await USAspendingAdapter(http).execute(
        "awards.search",
        USAspendingSearchOptions(query="broadband", limit=1),
        request_id="test",
    )
    await http.close()
    assert result.data["awards"] == [{"Award ID": "A-1"}]
    assert result.page is not None
    assert result.page.next_cursor is None


async def test_npi_search_requires_a_search_term() -> None:
    from pydantic import ValidationError

    from pergamon.providers.government import NPISearchOptions

    with pytest.raises(ValidationError):
        NPISearchOptions()


async def test_npi_search_maps_filters_and_pagination(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["version"] == "2.1"
        assert request.url.params["last_name"] == "Smith"
        assert request.url.params["state"] == "CA"
        return httpx.Response(
            200,
            json={"result_count": 30, "results": [{"number": "1234567890"}]},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await NPIAdapter(http).execute(
        "providers.search",
        NPISearchOptions(last_name="Smith", state="CA", limit=20),
        request_id="test",
    )
    await http.close()
    assert result.page is not None
    assert result.page.next_cursor == "20"


async def test_sec_resolves_ticker_with_contact(settings) -> None:
    configured = settings.model_copy(update={"contact_email": "test@example.com"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(
                200,
                json={"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}},
            )
        assert request.url.path == "/submissions/CIK0000320193.json"
        return httpx.Response(200, json={"cik": "0000320193", "name": "Apple Inc."})

    http = HttpGateway(configured, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await SECAdapter(configured, http).execute(
        "companies.get",
        SECCompanyOptions(identifier="AAPL"),
        request_id="test",
    )
    await http.close()
    assert result.data["company"]["name"] == "Apple Inc."


async def test_sec_requires_contact_email(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    with pytest.raises(ProviderNotConfigured):
        await SECAdapter(settings, http).execute(
            "companies.get",
            SECCompanyOptions(identifier="AAPL"),
            request_id="test",
        )
    await http.close()


async def test_openfda_ndc_and_510k_use_generic_search_options(settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/drug/ndc.json":
            return httpx.Response(
                200,
                json={
                    "meta": {"results": {"total": 1}},
                    "results": [
                        {
                            "product_ndc": "29485-7533",
                            "brand_name": "Bayer Genuine Aspirin",
                            "generic_name": "Bayer Genuine Aspirin",
                        }
                    ],
                },
            )
        assert request.url.path == "/device/510k.json"
        return httpx.Response(
            200,
            json={
                "meta": {"results": {"total": 1}},
                "results": [
                    {
                        "k_number": "K232410",
                        "device_name": "SmartChest",
                        "applicant": "Milvue",
                    }
                ],
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = OpenFDAAdapter(settings, http)
    ndc = await adapter.execute(
        "drug.ndc.search",
        OpenFDAEndpointOptions(search="brand_name:aspirin", limit=1),
        request_id="test",
    )
    device = await adapter.execute(
        "device.510k.search",
        OpenFDAEndpointOptions(search="product_code:QFM", limit=1),
        request_id="test",
    )
    await http.close()
    assert seen == ["/drug/ndc.json", "/device/510k.json"]
    assert ndc.data["results"][0]["product_ndc"] == "29485-7533"
    assert device.data["results"][0]["k_number"] == "K232410"
