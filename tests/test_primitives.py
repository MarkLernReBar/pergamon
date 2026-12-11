from __future__ import annotations

import httpx

from pergamon.app import create_app
from pergamon.primitive_utils import generic_primitives
from pergamon.primitives import PRIMITIVE_ADAPTER, PRIMITIVE_TYPES, primitive_catalog


def test_all_primitive_kinds_have_valid_minimal_examples() -> None:
    examples = {
        "publication": {"title": "Paper"},
        "organization": {"title": "Org", "name": "Org"},
        "person": {"title": "Person", "name": "Person"},
        "job_posting": {"title": "Engineer"},
        "product": {"title": "Product", "name": "Product"},
        "event": {"title": "Event", "name": "Event"},
        "place": {"title": "Place", "name": "Place"},
        "dataset": {"title": "Dataset", "name": "Dataset"},
        "filing": {"title": "Filing", "entity_name": "Company"},
        "award": {"title": "Award", "recipient_name": "Company"},
        "observation": {"title": "Observation", "metric": "temperature", "value": 20},
        "study": {"title": "Study"},
        "compound": {"title": "Compound", "name": "Compound"},
        "taxon": {"title": "Taxon", "scientific_name": "Quercus"},
        "discussion": {"title": "Discussion"},
        "document": {"title": "Document"},
        "entity": {"title": "Entity", "name": "Entity", "entity_type": "thing"},
    }
    assert {item.model_fields["kind"].default for item in PRIMITIVE_TYPES} == set(examples)
    for kind, fields in examples.items():
        primitive = PRIMITIVE_ADAPTER.validate_python(
            {"kind": kind, "id": f"test:{kind}", "provider": "test", **fields}
        )
        assert primitive.kind == kind

    assert len(primitive_catalog()["kinds"]) == 17


def test_generic_primitives_keep_record_attributes() -> None:
    primitives = generic_primitives(
        "test",
        "records",
        {"records": [{"id": "1", "title": "Record", "custom": {"x": 1}}]},
    )
    assert len(primitives) == 1
    assert primitives[0].kind == "entity"
    assert primitives[0].attributes["custom"] == {"x": 1}


async def test_primitives_endpoints_and_coverage(settings) -> None:
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        schema = await client.get("/v1/primitives")
        coverage = await client.get("/v1/primitives/coverage")
    assert schema.status_code == 200
    assert len(schema.json()["kinds"]) == 17
    typed = coverage.json()["typed"]
    generic = coverage.json()["generic"]
    assert "works.search" in typed["crossref"]
    assert "breweries.search" in typed["openbrewerydb"]
    assert all(isinstance(capabilities, list) for capabilities in generic.values())


async def test_execution_includes_typed_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "message": {
                    "total-results": 1,
                    "items": [
                        {
                            "DOI": "10.1000/test",
                            "title": ["A test paper"],
                            "author": [{"given": "Ada", "family": "Lovelace"}],
                            "URL": "https://doi.org/10.1000/test",
                        }
                    ],
                }
            },
        )

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/scrape",
            json={
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": "test", "limit": 1},
            },
        )
    primitive = response.json()["primitives"][0]
    assert primitive["kind"] == "publication"
    assert primitive["title"] == "A test paper"
    assert primitive["authors"] == ["Ada Lovelace"]
