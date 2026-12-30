from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.civic_sources import (
    CamaraDeputadosAdapter,
    CanadaOpenParliamentAdapter,
    EuParliamentAdapter,
    OireachtasAdapter,
    ScotlandParliamentAdapter,
    UkParliamentAdapter,
    build_adapters,
)

UK_SEARCH = {
    "items": [
        {
            "value": {
                "id": 4514,
                "nameDisplayAs": "Sir Keir Starmer",
                "nameFullTitle": "Rt Hon Sir Keir Starmer",
                "latestParty": {"name": "Labour", "abbreviation": "Lab"},
                "latestHouseMembership": {"house": 1, "membershipFrom": "Holborn and St Pancras",
                                          "membershipStartDate": "2015-05-07T00:00:00"},
            }
        }
    ],
    "totalResults": 1,
}

EU_MEPS = {
    "data": [
        {"id": "person/840", "identifier": "840", "label": "Charles GOERENS",
         "familyName": "Goerens", "givenName": "Charles"},
    ],
    "@context": [],
}

CANADA_POLITICIANS = {
    "objects": [
        {"name": "Ziad Aboultaif", "url": "/politicians/ziad-aboultaif/",
         "current_party": {"short_name": {"en": "Conservative"}},
         "current_riding": {"province": "AB", "name": {"en": "Edmonton Manning"}}},
    ],
    "pagination": {"offset": 0, "limit": 1, "next_url": "/politicians/?offset=1"},
}

CANADA_VOTES = {
    "objects": [
        {"bill_url": None, "session": "45-1", "number": 250, "date": "2026-12-08",
         "description": {"en": "3rd reading of Bill C-44", "fr": ""}},
    ],
    "pagination": {},
}

OIREACHTAS_MEMBERS = {
    "head": {"counts": {"memberCount": 1929, "resultCount": 1}},
    "results": [
        {"member": {"memberCode": "Starmer-K", "fullName": "Keir Starmer",
                    "uri": "https://data.oireachtas.ie/ie/oireachtas/member/id/Starmer-K",
                    "memberships": [{"membership": {"house": {"showAs": "33rd Dáil"}}}]}}
    ],
}

OIREACHTAS_BILLS = {
    "head": {"counts": {"billCount": 6098, "resultCount": 1}},
    "results": [
        {"bill": {"billNo": "121", "billYear": "2026", "billType": "Public",
                  "shortTitle": "Housing Bill 2026",
                  "uri": "https://data.oireachtas.ie/ie/oireachtas/bill/2026/121"}}
    ],
}

OIREACHTAS_DIVISIONS = {
    "head": {"counts": {"divisionCount": 10000, "resultCount": 1}},
    "results": [
        {"division": {
            "date": "2026-12-10", "voteId": "vote_1", "outcome": "Carried",
            "house": {"showAs": "27th Seanad"},
            "subject": {"showAs": "Question put: \"That the Bill be now read a Second Time.\""},
            "tallies": {"tallyType": "Overall Result", "yesCount": 30, "noCount": 10},
            "uri": "https://data.oireachtas.ie/ie/oireachtas/division/house/seanad/27/2026-12-10/vote_1",
        }}
    ],
}

CAMARA_DEPUTIES = {
    "dados": [
        {"id": 204536, "nome": "Kim Kataguiri", "siglaPartido": "UNIÃO", "siglaUf": "SP",
         "idLegislatura": 57, "uri": "https://dadosabertos.camara.leg.br/api/v2/deputados/204536"}
    ],
    "links": [],
}

SCOTLAND_MEMBERS = [
    {"PersonID": 1735, "ParliamentaryName": "Constance, Angela", "PreferredName": "Angela",
     "IsCurrent": True},
    {"PersonID": 1741, "ParliamentaryName": "Baillie, Jackie", "PreferredName": "Jackie",
     "IsCurrent": False},
]

RIKSDAG_MEMBERS = {
    "personlista": {
        "person": [
            {"sourceid": "abc-123", "tilltalsnamn": "Carl", "efternamn": "Nordblom",
             "parti": "M", "valkrets": "Stockholms kommun",
             "status": "Tjänstgörande riksdagsledamot"},
            {"sourceid": "def-456", "tilltalsnamn": "Ann", "efternamn": "Nordblom",
             "parti": "S", "valkrets": "Malmö kommun", "status": "Lämnat riksdagen"},
        ]
    }
}


def _gateway(settings: Any, handler: Any) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_build_adapters_has_unique_providers(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    await http.close()

    ids = [adapter.provider_id for adapter in adapters]
    assert len(ids) == len(set(ids)) == 6
    for adapter in adapters:
        assert adapter.primitive_capabilities()
        for capability in adapter.descriptor.capabilities:
            assert capability.summary
            assert capability.input_model.model_json_schema()


async def test_uk_members_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "members-api.parliament.uk"
        assert request.url.params["Name"] == "Starmer"
        assert request.url.params["limit"] == "5"
        assert request.url.params["skip"] == "0"
        return httpx.Response(200, json=UK_SEARCH)

    http = _gateway(settings, handler)
    result = await call_adapter(
        UkParliamentAdapter(http), "members.search", {"name": "Starmer", "limit": 5}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    member = result.data["members"][0]
    assert member["display_name"] == "Sir Keir Starmer"
    assert member["house"] == "House of Commons"
    assert member["constituency"] == "Holborn and St Pancras"
    person = result.primitives[0]
    assert person.id == "uk-parliament:member/4514"
    assert person.kind == "person"
    assert "Labour" in person.roles
    assert result.page and result.page.total == 1


async def test_uk_member_get_maps_single_record(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/Members/4514"
        return httpx.Response(200, json=UK_SEARCH["items"][0])

    http = _gateway(settings, handler)
    result = await call_adapter(UkParliamentAdapter(http), "members.get", {"member_id": 4514})
    await http.close()

    assert result.data["count"] == 1
    assert result.primitives[0].id == "uk-parliament:member/4514"


async def test_uk_member_get_propagates_upstream_404(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(404, json={}))
    with pytest.raises(UpstreamError, match="HTTP 404"):
        await call_adapter(UkParliamentAdapter(http), "members.get", {"member_id": 999999})
    await http.close()


async def test_eu_meps_search_sends_term_and_pagination(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.europarl.europa.eu"
        assert request.url.params["parliamentary-term"] == "10"
        assert request.url.params["limit"] == "2"
        assert request.url.params["offset"] == "0"
        assert request.url.params["format"] == "application/ld+json"
        return httpx.Response(200, json=EU_MEPS)

    http = _gateway(settings, handler)
    result = await call_adapter(
        EuParliamentAdapter(http), "meps.search", {"parliamentary_term": 10, "limit": 2}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    person = result.primitives[0]
    assert person.id == "eu-parliament:person/840"
    assert person.given_name == "Charles"
    assert person.family_name == "Goerens"


async def test_canada_politicians_and_votes(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.openparliament.ca"
        assert request.url.params["format"] == "json"
        if request.url.path.endswith("/politicians/"):
            assert request.url.params["limit"] == "1"
            return httpx.Response(200, json=CANADA_POLITICIANS)
        assert request.url.path.endswith("/votes/")
        assert request.url.params["date"] == "2026-12-08"
        return httpx.Response(200, json=CANADA_VOTES)

    http = _gateway(settings, handler)
    adapter = CanadaOpenParliamentAdapter(http)
    politicians = await call_adapter(adapter, "politicians.list", {"limit": 1})
    votes = await call_adapter(adapter, "votes.list", {"limit": 2, "date": "2026-12-08"})
    await http.close()

    politician = politicians.data["politicians"][0]
    assert politician["name"] == "Ziad Aboultaif"
    assert politician["party"] == "Conservative"
    assert politicians.primitives[0].id == "canada-openparliament:politician/ziad-aboultaif"
    assert politicians.page and politicians.page.next_cursor == "1"

    vote = votes.data["votes"][0]
    assert vote["session"] == "45-1" and vote["number"] == 250
    event = votes.primitives[0]
    assert event.kind == "event"
    assert event.start_at is not None and event.start_at.year == 2026
    assert votes.data["count"] == 1 == len(votes.primitives)


async def test_oireachtas_members_legislation_divisions(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.oireachtas.ie"
        if "/members" in str(request.url):
            assert request.url.params["skip"] == "0"
            return httpx.Response(200, json=OIREACHTAS_MEMBERS)
        if "/legislation" in str(request.url):
            assert request.url.params["limit"] == "1"
            return httpx.Response(200, json=OIREACHTAS_BILLS)
        assert request.url.path.endswith("/divisions")
        return httpx.Response(200, json=OIREACHTAS_DIVISIONS)

    http = _gateway(settings, handler)
    adapter = OireachtasAdapter(http)
    members = await call_adapter(adapter, "members.list", {"limit": 1, "skip": 0})
    bills = await call_adapter(adapter, "legislation.list", {"limit": 1})
    divisions = await call_adapter(adapter, "divisions.list", {"limit": 2, "skip": 0})
    await http.close()

    member = members.data["members"][0]
    assert member["full_name"] == "Keir Starmer"
    assert member["houses"] == ["33rd Dáil"]
    assert members.primitives[0].id == "ireland-oireachtas:member/Starmer-K"
    assert members.page and members.page.total == 1

    bill = bills.data["bills"][0]
    assert bill["title"] == "Housing Bill 2026"
    assert bills.primitives[0].kind == "publication"
    assert bills.data["count"] == 1 == len(bills.primitives)

    division = divisions.data["divisions"][0]
    assert division["outcome"] == "Carried"
    assert division["tallies"]["yesCount"] == 30
    event = divisions.primitives[0]
    assert event.kind == "event"
    assert event.start_at is not None and event.start_at.year == 2026
    assert divisions.data["count"] == 1 == len(divisions.primitives)


async def test_camara_deputies_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "dadosabertos.camara.leg.br"
        assert request.url.params["nome"] == "Kataguiri"
        assert request.url.params["idLegislatura"] == "57"
        assert request.url.params["itens"] == "5"
        assert request.url.params["pagina"] == "1"
        return httpx.Response(200, json=CAMARA_DEPUTIES)

    http = _gateway(settings, handler)
    result = await call_adapter(
        CamaraDeputadosAdapter(http),
        "deputies.search",
        {"name": "Kataguiri", "legislature": 57, "items": 5},
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    deputy = result.data["deputies"][0]
    assert deputy["name"] == "Kim Kataguiri"
    assert deputy["state"] == "SP"
    assert result.primitives[0].id == "brazil-camara:deputy/204536"
    assert "UNIÃO-SP" in result.primitives[0].roles


async def test_scotland_members_filters_client_side(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.parliament.scot"
        assert request.url.path == "/api/members"
        return httpx.Response(200, json=SCOTLAND_MEMBERS)

    http = _gateway(settings, handler)
    adapter = ScotlandParliamentAdapter(http)
    serving = await call_adapter(
        adapter, "members.search", {"query": "constance", "serving_only": True}
    )
    former = await call_adapter(
        adapter, "members.search", {"query": "baillie", "serving_only": False}
    )
    await http.close()

    assert serving.data["count"] == 1 == len(serving.primitives)
    assert serving.data["members"][0]["is_current"] is True
    assert serving.primitives[0].id == "scotland-parliament:msp/1735"
    assert former.data["count"] == 1
    assert former.data["members"][0]["is_current"] is False


async def test_scotland_members_honest_empty(settings) -> None:
    http = _gateway(
        settings, lambda request: httpx.Response(200, json=SCOTLAND_MEMBERS)
    )
    result = await call_adapter(
        ScotlandParliamentAdapter(http), "members.search", {"query": "zzzz"}
    )
    await http.close()

    assert result.data["count"] == 0
    assert result.data["members"] == []
    assert result.primitives == []


async def test_options_reject_unknown_and_invalid_fields(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapter = UkParliamentAdapter(http)
    with pytest.raises(ValidationError):
        adapter.capability("members.search").input_model.model_validate(
            {"name": "Starmer", "party": "Labour"}
        )
    with pytest.raises(ValidationError):
        adapter.capability("members.search").input_model.model_validate({"name": "S"})
    with pytest.raises(ValidationError):
        CanadaOpenParliamentAdapter(http).capability("votes.list").input_model.model_validate(
            {"date": "08-12-2026"}
        )
    with pytest.raises(ValidationError):
        CamaraDeputadosAdapter(http).capability("deputies.search").input_model.model_validate(
            {"name": "Kataguiri", "page": 0}
        )
    await http.close()


CHANGED_AND_EMPTY = [
    (UkParliamentAdapter, "members.search", {"name": "Smith"}, "items", {"member": {"no": 1}}),
    (EuParliamentAdapter, "meps.search", {}, "data", {"name": "A"}),
    (CanadaOpenParliamentAdapter, "politicians.list", {}, "objects", {"title": "A"}),
    (CanadaOpenParliamentAdapter, "votes.list", {}, "objects", {"title": "A"}),
    (OireachtasAdapter, "members.list", {}, "results", {"person": {"fullName": "A"}}),
    (OireachtasAdapter, "legislation.list", {}, "results", {"act": {"billNo": "1"}}),
    (OireachtasAdapter, "divisions.list", {}, "results", {"vote": {"voteId": "1"}}),
    (CamaraDeputadosAdapter, "deputies.search", {"name": "Silva"}, "dados", {"name": "A"}),
    (ScotlandParliamentAdapter, "members.search", {"query": "Smith"}, None, {"Name": "Smith"}),
]


@pytest.mark.parametrize(("adapter_type", "capability", "options", "key", "row"), CHANGED_AND_EMPTY)
async def test_changed_rows_raise_and_an_empty_list_stays_empty(
    settings, adapter_type, capability, options, key, row
) -> None:
    async def ask(rows: list[Any]) -> Any:
        body = {key: rows} if key else rows
        http = _gateway(settings, lambda request: httpx.Response(200, json=body))
        try:
            return await call_adapter(adapter_type(http), capability, options)
        finally:
            await http.close()

    with pytest.raises(UpstreamError, match="not evidence"):
        await ask([row, "text"])
    empty = await ask([])
    assert empty.data["count"] == 0
    assert "note" not in empty.data


async def test_a_partly_unreadable_page_keeps_the_good_rows(settings) -> None:
    rows = [{"id": 1, "nome": "Ana Silva"}, {"name": "B"}]
    http = _gateway(settings, lambda request: httpx.Response(200, json={"dados": rows}))
    result = await call_adapter(
        CamaraDeputadosAdapter(http), "deputies.search", {"name": "Silva", "items": 2}
    )
    await http.close()
    assert result.data["count"] == 1
    assert "1 of 2 rows" in result.data["note"]
    assert result.page.next_cursor == "2"


async def test_uk_member_without_a_name_raises(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={"value": {"no": 4514}}))
    with pytest.raises(UpstreamError):
        await call_adapter(UkParliamentAdapter(http), "members.get", {"member_id": 4514})
    await http.close()
