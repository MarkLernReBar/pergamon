from __future__ import annotations

import httpx
from conftest import call_adapter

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
