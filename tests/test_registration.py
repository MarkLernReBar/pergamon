"""A registry search hit is insufficient evidence of a legal identity."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.mappers_government import _gleif_organization
from pergamon.registration import _match_name, interpret


@pytest.mark.parametrize(
    "jurisdiction,number,expected",
    [
        ("BR", "00.000.000/0001-91", "00000000000191"),
        ("BR", "00.000.000/0001-92", None),
        ("BR", "not recorded", None),
        ("BE", "00.000.000/0001-91", None),
    ],
)
def test_only_a_domestic_checksummed_number_can_be_followed(jurisdiction, number, expected):
    entity = {
        "jurisdiction": jurisdiction,
        "legalName": {"name": "Pair SA"},
        "registeredAs": number,
    }
    record = _gleif_organization("gleif", {"id": "1" * 20, "attributes": {"entity": entity}})
    assert record.identifiers.get("cnpj") == expected


def test_keep_a_specific_legal_name_and_require_evidence_for_any_trade_name():
    route = interpret("Find the CNPJ for Luz Azul S.A. Which city is on file?")
    assert route and route.calls[0].options["query"] == "Luz Azul S.A."
    assert _match_name(route, "LUZ AZUL S A")
    assert not _match_name(route, "LUZ AZUL LTDA")
    assert not _match_name(route, "LUZ AZUL S A SOLAR")
    assert not _match_name(route, "LUZ AZUL S A SOLAR INDUSTRIA")
    qualified = interpret("Solar is listed as Luz Azul S.A. What is the CNPJ?")
    assert qualified and _match_name(qualified, "LUZ AZUL S A SOLAR")
    assert not _match_name(qualified, "LUZ AZUL S A SOL")


@pytest.mark.parametrize(
    "names,details,status,reads",
    [
        (["Harbour Fund"], {"charityNumber": "333331", "name": "The Harbour Fund"}, "complete", 2),
        (["Harbour Fund Trust"], {}, "empty", 1),
        (["Harbour Fund", "The Harbour Fund"], {}, "partial", 1),
        (["Harbour Fund"], {"charityNumber": "333332", "name": "Harbour Fund"}, "partial", 2),
        (["Harbour Fund"], {"charityNumber": "333331", "name": "Harbour Trust"}, "partial", 2),
    ],
)
def test_uk_charity_detail_must_agree_with_unique_name_and_number(
    settings, names, details, status, reads
):
    settings.enable_ask = True
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = request.url
        seen.append(url)
        if url.path == "/reconcile":
            assert json.loads(url.params["queries"])["q0"]["query"] == "Harbour Fund"
            matches = [{"name": name, "id": f"GB-CHC-{333331 + i}"} for i, name in enumerate(names)]
            return httpx.Response(200, json={"q0": {"result": matches}})
        assert "GB-CHC-333331" in url.path
        return httpx.Response(200, json=details)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as client:
        report = client.post("/v1/ask", json={"question": "Find UK charity Harbour Fund."}).json()
    assert report["status"] == status
    assert len(seen) == reads
    if status == "complete":
        (row,) = report["rows"]
        assert row["links"]["registration"]["status"] == "match"
        assert row["fields"]["directory_number"]["source"] == 0
        assert row["fields"]["identifiers"]["source"] == 1
    elif status == "partial":
        assert len(report["rows"]) == len(names)
        for row in report["rows"]:
            assert "registration" in row["gaps"]
            assert row["fields"]["title"]["confidence"] == "candidate"
            assert not row["links"]
    else:
        assert not report["rows"]
