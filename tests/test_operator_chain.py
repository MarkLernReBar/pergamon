import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.mappers_web import _operators, _registry_ids


def statement(value, **qualifiers):
    return {
        "rank": "normal",
        "mainsnak": {"datavalue": {"value": value}},
        "qualifiers": qualifiers,
    }


def test_no_claim_from_ambiguous_or_deprecated_tax_numbers():
    a = statement("42-0000001")
    b = statement("42-0000002")
    assert not _registry_ids({"claims": {"P1297": [a, b]}})
    assert _registry_ids({"claims": {"P1297": [a, {**b, "rank": "deprecated"}]}}) == {
        "ein": "42-0000001"
    }


def test_excludes_expired_future_or_part_only_operators():
    claims = [
        statement({"id": "Q30"}, P582=[{}]),
        statement({"id": "Q31"}, P518=[{}]),
        statement(
            {"id": "Q32"}, P580=[{"datavalue": {"value": {"time": "+2999-01-01T00:00:00Z"}}}]
        ),
        statement({"id": "Q33"}),
    ]
    assert list(_operators({"claims": {"P137": claims}})) == ["Q33"]


def test_operator_and_registry_form_an_auditable_chain(settings):
    settings.enable_ask = True
    tax_id = 420000001

    def respond(request: httpx.Request):
        if request.url.host == "projects.propublica.org":
            assert request.url.path.endswith("/420000001.json")
            return httpx.Response(
                200,
                json={
                    "organization": {
                        "ein": tax_id,
                        "name": "Independent Foundation",
                        "state": "NY",
                        "city": "Utica",
                    }
                },
            )
        assert request.url.host == "www.wikidata.org"
        query = request.url.params
        if query["action"] == "wbsearchentities":
            assert query["search"] == "Open Index"
            return httpx.Response(
                200, json={"searchinfo": {}, "search": [{"id": "Q10", "label": "Open Index"}]}
            )
        entity = query["ids"]
        claims = (
            {"P137": [statement({"id": "Q11"})]}
            if entity == "Q10"
            else {"P1297": [statement("42-0000001")]}
        )
        return httpx.Response(200, json={"entities": {entity: {"id": entity, "claims": claims}}})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        payload = {
            "question": "Which nonprofit runs Open Index and what is its EIN?",
            "fresh": True,
        }
        result = api.post("/v1/ask", json=payload).raise_for_status().json()
        assert result["status"] == "complete"
        (row,) = result["rows"]
        assert set(row["links"]) == {"operator", "tax_registration"}
        assert (
            row["fields"]["operator_ein"]["value"] == row["fields"]["identifiers"]["value"]["ein"]
        )
        tax_id = 420000009
        rejected = api.post("/v1/ask", json=payload).raise_for_status().json()
        assert not rejected["rows"] and rejected["status"] == "failed"
