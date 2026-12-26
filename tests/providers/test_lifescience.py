from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.lifescience import (
    AlphaFoldAdapter,
    ChEMBLAdapter,
    PubChemAdapter,
    UniProtAdapter,
)


async def test_uniprot_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["query"] == "gene:BRCA2"
        return httpx.Response(
            200,
            json={"results": [{"primaryAccession": "P51587"}]},
            headers={"x-total-results": "1"},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        UniProtAdapter(http), "proteins.search", {"query": "gene:BRCA2", "size": 1}
    )
    await http.close()
    assert result.data["results"][0]["primaryAccession"] == "P51587"


async def test_alphafold_predictions(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/prediction/P21359")
        return httpx.Response(200, json=[{"entryId": "AF-P21359-F1"}])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(AlphaFoldAdapter(http), "predictions.get", {"qualifier": "P21359"})
    await http.close()
    assert result.data["predictions"][0]["entryId"] == "AF-P21359-F1"


async def test_chembl_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "molecules": [{"molecule_chembl_id": "CHEMBL25"}],
                "page_meta": {"total_count": 1},
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        ChEMBLAdapter(http), "molecules.search", {"query": "aspirin", "limit": 1}
    )
    await http.close()
    assert result.data["molecules"][0]["molecule_chembl_id"] == "CHEMBL25"


async def test_pubchem_search_limits_properties(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "PropertyTable": {
                    "Properties": [
                        {"CID": 1, "MolecularFormula": "C2H6O"},
                        {"CID": 2, "MolecularFormula": "C2H6O"},
                    ]
                }
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        PubChemAdapter(http), "compounds.search", {"name": "ethanol", "limit": 1}
    )
    await http.close()
    assert result.data["count"] == 1
    assert result.data["properties"][0]["CID"] == 1


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options", "record"),
    [
        (UniProtAdapter, "proteins.get", {"accession": "P51587"}, {"primaryAccession": "P51587"}),
        (
            ChEMBLAdapter,
            "molecules.get",
            {"chembl_id": "CHEMBL25"},
            {"molecule_chembl_id": "CHEMBL25"},
        ),
    ],
)
async def test_a_record_without_its_id_is_an_error(
    settings, adapter_type, capability, options, record
) -> None:
    async def ask(status, body):
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(adapter_type(http), capability, options)
        finally:
            await http.close()

    for body in ({}, {"status": "ok"}):
        with pytest.raises(UpstreamError):
            await ask(200, body)
    with pytest.raises(ResourceNotFound):
        await ask(404, {})
    assert record in (await ask(200, record)).data.values()
