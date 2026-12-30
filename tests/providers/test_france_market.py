from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.business_sources import FranceRechercheEntreprisesAdapter
from pergamon.providers.france_market import FranceMarketOptions, department_of_commune

INPUT = {"activity": "62.01Z", "department": "75", "limit": 5, "page": 1}


def _establishment(
    siret: str, commune: str, *, state: str = "A", head_office: bool = False
) -> dict[str, object]:
    return {
        "siret": siret,
        "commune": commune,
        "code_postal": commune[:2] + "001",
        "libelle_commune": "PARIS",
        "adresse": "6 RUE DE VENTADOUR 75001 PARIS",
        "etat_administratif": state,
        "est_siege": head_office,
        "date_creation": "2017-07-01",
        "activite_principale": "62.01Z",
    }


def _row(
    siren: str,
    establishments: list[dict[str, object]] | None,
    *,
    unit_state: str = "A",
    naf: str = "62.01Z",
    legal_form: str = "5710",
    siege_department: str = "67",
) -> dict[str, object]:
    row: dict[str, object] = {
        "siren": siren,
        "nom_complet": f"COMPANY {siren}",
        "nom_raison_sociale": f"COMPANY {siren}",
        "activite_principale": naf,
        "activite_principale_naf25": "62.10Y",
        "etat_administratif": unit_state,
        "nature_juridique": legal_form,
        "categorie_entreprise": "PME",
        "date_creation": "1991-01-01",
        "date_mise_a_jour_insee": "2026-11-26T09:00:34",
        "nombre_etablissements_ouverts": 7,
        "siege": {
            "siret": f"{siren}00016",
            "adresse": "4 RUE X 67000 STRASBOURG",
            "departement": siege_department,
            "commune": "67482",
        },
    }
    if establishments is not None:
        row["matching_etablissements"] = establishments
    return row


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def _market(settings, payload: dict[str, object], options=INPUT, status: int = 200):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=payload)

    http = _gateway(settings, handler)
    try:
        result = await call_adapter(
            FranceRechercheEntreprisesAdapter(http), "companies.market", dict(options)
        )
    finally:
        await http.close()
    return result, seen


async def test_market_sends_unit_and_establishment_filters(settings) -> None:
    result, seen = await _market(
        settings,
        {"results": [], "total_results": 0, "page": 1, "per_page": 5, "total_pages": 0},
    )
    params = seen[0].url.params
    assert seen[0].url.host == "recherche-entreprises.api.gouv.fr"
    assert seen[0].url.path == "/search"
    assert dict(params) == {
        "activite_principale": "62.01Z",
        "departement": "75",
        "etat_administratif": "A",
        "minimal": "true",
        "include": "siege,matching_etablissements",
        "limite_matching_etablissements": "100",
        "page": "1",
        "per_page": "5",
    }
    assert result.data["count"] == 0
    assert result.page is not None and result.page.next_cursor is None

    _, seen_corp = await _market(
        settings,
        {"results": [], "total_results": 0, "page": 1, "per_page": 5, "total_pages": 0},
        {**INPUT, "include_sole_traders": False},
    )
    assert seen_corp[0].url.params["est_entrepreneur_individuel"] == "false"


async def test_market_proves_local_establishment_not_head_office(settings) -> None:
    rows = [
        _row(
            "380474494",
            [
                _establishment("38047449400388", "75101"),
                _establishment("38047449400495", "75109", state="F"),
            ],
        ),
        _row(
            "111111111",
            [_establishment("11111111100010", "75108", head_office=True)],
            siege_department="75",
        ),
        # head office in Paris but the matched establishments are closed: no local proof
        _row(
            "222222222",
            [_establishment("22222222200010", "75101", state="F")],
            siege_department="75",
        ),
        # matched establishment is in another department (nationwide branch, wrong geography)
        _row("333333333", [_establishment("33333333300010", "69123")]),
        _row("444444444", None),
        _row("555555555", [_establishment("55555555500010", "75101")], unit_state="C"),
        _row("666666666", [_establishment("66666666600010", "75101")], naf="62.02A"),
        _row("777777777", [_establishment("77777777700010", "75101")], legal_form="1000"),
    ]
    result, _ = await _market(
        settings,
        {"results": rows, "total_results": 8, "page": 1, "per_page": 8, "total_pages": 1},
        {"activity": "62.01Z", "department": "75", "limit": 8, "page": 1},
    )
    data = result.data
    assert [r["siren"] for r in data["records"]] == ["380474494", "111111111", "777777777"]
    first, second, third = data["records"]
    assert third["legal_form"] == "1000"
    assert first["local"]["siret"] == "38047449400388"
    assert first["local"]["department"] == "75"
    assert first["head_office_department"] == "67"
    assert first["head_office_in_department"] is False
    assert (first["local_open_establishments"], first["local_closed_establishments"]) == (1, 1)
    assert second["head_office_in_department"] is True
    assert second["local"]["is_head_office"] is True

    reasons = {item["siren"]: item["reason"] for item in data["excluded"]}
    assert reasons == {
        "222222222": "no_open_establishment_in_department",
        "333333333": "no_open_establishment_in_department",
        "444444444": "no_matched_establishment_returned",
        "555555555": "legal_unit_not_active",
        "666666666": "naf_mismatch",
    }
    assert data["count"] + data["excluded_count"] == data["upstream_rows"] == 8
    assert data["upstream_total"] == 8
    assert data["upstream_total_is_lower_bound"] is False
    assert result.page is not None and result.page.total == 8 and result.page.next_cursor is None

    # Opt-in exclusion of sole traders still works when explicitly requested.
    corp_only, _ = await _market(
        settings,
        {"results": rows, "total_results": 8, "page": 1, "per_page": 8, "total_pages": 1},
        {
            "activity": "62.01Z",
            "department": "75",
            "limit": 8,
            "page": 1,
            "include_sole_traders": False,
        },
    )
    assert [r["siren"] for r in corp_only.data["records"]] == ["380474494", "111111111"]
    assert {item["siren"]: item["reason"] for item in corp_only.data["excluded"]}["777777777"] == (
        "natural_person"
    )

    primitive = result.primitives[0]
    assert primitive.kind == "organization"
    assert primitive.jurisdiction == "FR"
    assert primitive.headquarters == "4 RUE X 67000 STRASBOURG"
    assert primitive.identifiers == {
        "siren": "380474494",
        "naf": "62.01Z",
        "siret_local": "38047449400388",
        "siret_head_office": "38047449400016",
    }
    assert primitive.attributes["department"] == "75"
    assert primitive.attributes["head_office_in_department"] is False
    assert primitive.attributes["local_sirets"] == ["38047449400388"]
    assert len(result.primitives) == len(data["records"])


async def test_market_reports_capped_total_and_next_page(settings) -> None:
    rows = [_row(f"{i:09d}", [_establishment(f"{i:09d}00010", "75101")]) for i in range(1, 6)]
    result, seen = await _market(
        settings,
        {"results": rows, "total_results": 10000, "page": 1, "per_page": 5, "total_pages": 2000},
    )
    assert result.data["upstream_total_is_lower_bound"] is True
    assert result.data["has_next"] is True
    assert result.page is not None
    assert result.page.next_cursor == "2"
    assert result.page.total is None
    assert seen[0].url.params["page"] == "1"


async def test_market_last_reachable_page_has_no_next(settings) -> None:
    options = {"activity": "62.01Z", "department": "75", "limit": 25, "page": 400}
    result, _ = await _market(
        settings,
        {"results": [], "total_results": 10000, "page": 400, "per_page": 25, "total_pages": 400},
        options,
    )
    assert result.data["has_next"] is False
    assert result.page is not None and result.page.next_cursor is None


async def test_market_corsica_and_overseas_departments(settings) -> None:
    corsica, _ = await _market(
        settings,
        {
            "results": [_row("841218118", [_establishment("84121811800010", "2A211")])],
            "total_results": 1,
        },
        {"activity": "62.01Z", "department": "2A", "limit": 5, "page": 1},
    )
    assert corsica.data["records"][0]["local"]["department"] == "2A"
    overseas, _ = await _market(
        settings,
        {
            "results": [_row("500132758", [_establishment("50013275800010", "97128")])],
            "total_results": 1,
        },
        {"activity": "62.01Z", "department": "971", "limit": 5, "page": 1},
    )
    assert overseas.data["records"][0]["local"]["commune_code"] == "97128"
    # a metropolitan-prefix department must not match an overseas commune
    wrong, _ = await _market(
        settings,
        {
            "results": [_row("500132758", [_establishment("50013275800010", "97128")])],
            "total_results": 1,
        },
        {"activity": "62.01Z", "department": "95", "limit": 5, "page": 1},
    )
    assert wrong.data["count"] == 0
    assert wrong.data["excluded"][0]["reason"] == "no_open_establishment_in_department"


async def test_market_truncated_matches_are_flagged(settings) -> None:
    many = [_establishment(f"12345678900{i:03d}"[:14], "75101") for i in range(100)]
    result, _ = await _market(settings, {"results": [_row("123456789", many)], "total_results": 1})
    record = result.data["records"][0]
    assert record["local_establishments_truncated"] is True
    assert len(record["local_sirets"]) == 10


async def test_market_malformed_upstream_is_an_error_not_a_gap(settings) -> None:
    with pytest.raises(UpstreamError):
        await _market(settings, {"results": ["not-an-object"], "total_results": 1})
    with pytest.raises(UpstreamError):
        await _market(settings, {"results": [], "page": 1})
    with pytest.raises(UpstreamError):
        await _market(settings, {"erreur": "invalid"}, status=400)


@pytest.mark.parametrize(
    "bad",
    [
        {"activity": "62.01", "department": "75"},
        {"activity": "6201Z", "department": "75"},
        {"activity": "62.01z", "department": "75"},
        {"activity": "62.01Z", "department": "20"},
        {"activity": "62.01Z", "department": "99"},
        {"activity": "62.01Z", "department": "985"},
        {"activity": "62.01Z", "department": "2a"},
        {"activity": "62.01Z", "department": "75", "limit": 26},
        {"activity": "62.01Z", "department": "75", "limit": 25, "page": 401},
        {"activity": "62.01Z", "department": "75", "name": "acme"},
        {"activity": "62.01Z"},
    ],
)
def test_market_rejects_invalid_input(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        FranceMarketOptions.model_validate(bad)


@pytest.mark.parametrize(
    ("code", "department"),
    [
        ("75101", "75"),
        ("2A004", "2A"),
        ("2B033", "2B"),
        ("97101", "971"),
        ("98613", "986"),
        ("7510", None),
        (None, None),
    ],
)
def test_department_of_commune(code: str | None, department: str | None) -> None:
    assert department_of_commune(code) == department


def test_market_capability_is_declared() -> None:
    adapter = FranceRechercheEntreprisesAdapter(None)  # type: ignore[arg-type]
    assert "companies.market" in adapter.primitive_capabilities()
    assert adapter.capability("companies.market").input_model is FranceMarketOptions


def test_workflow_can_continue_after_an_entire_page_is_filtered_out(settings):
    from fastapi.testclient import TestClient

    from pergamon.app import create_app

    def respond(request):
        closed = request.url.params["page"] == "1"
        row = _row(
            "380474494", [_establishment("38047449400388", "75101", state="F" if closed else "A")]
        )
        return httpx.Response(200, json={"results": [row], "total_results": 2})

    app = create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    with TestClient(app) as api:
        first = (
            api.post(
                "/v1/workflows/run",
                json={
                    "workflow": "market",
                    "limit": 1,
                    "inputs": {"activity": "62.01Z", "department": "75"},
                },
            )
            .raise_for_status()
            .json()
        )
        assert first["status"] == "empty" and not first["rows"]
        source = first["sources"][0]
        assert source["excluded"] == 1 and source["next_call"]["options"]["page"] == 2
        more = api.post("/v1/records", json={"calls": [source["next_call"]]}).raise_for_status()
        record = more.json()["sources"][0]["records"][0]
        assert record["facts"]["local_siret"] == "38047449400388"


async def test_market_tells_changed_rows_from_no_matches(settings) -> None:
    changed = _row("111111111", [])
    changed["etat"] = changed.pop("etat_administratif")
    with pytest.raises(UpstreamError, match="etat_administratif"):
        await _market(settings, {"results": [changed], "total_results": 1, "page": 1})
    empty, _ = await _market(settings, {"results": [], "total_results": 0, "page": 1})
    assert empty.data["count"] == 0
