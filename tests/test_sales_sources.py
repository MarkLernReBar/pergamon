"""Fleet search, dataset finding and Form D details."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from pergamon.http import HttpGateway
from pergamon.providers.b2b_intelligence import (
    FormDSearchInput,
    SecFormDAdapter,
    _issuer_match,
    parse_form_d,
)
from pergamon.providers.sales_sources import (
    CarrierSearch,
    FindDatasets,
    FmcsaCensusAdapter,
    OpenDataFinder,
)

FORM_D = b"""<?xml version="1.0"?>
<edgarSubmission>
  <primaryIssuer>
    <entityName>Acme Robotics, Inc.</entityName>
    <issuerAddress><city>AUSTIN</city><stateOrCountry>TX</stateOrCountry></issuerAddress>
    <issuerPhoneNumber>5125550100</issuerPhoneNumber>
  </primaryIssuer>
  <relatedPersonsList><relatedPersonInfo>
    <relatedPersonName><firstName>Ada</firstName><lastName>Park</lastName></relatedPersonName>
    <relatedPersonRelationshipList><relationship>Executive Officer</relationship>
    <relationship>Director</relationship></relatedPersonRelationshipList>
    <relationshipClarification>CEO</relationshipClarification>
  </relatedPersonInfo></relatedPersonsList>
  <offeringData>
    <industryGroup><industryGroupType>Other Technology</industryGroupType></industryGroup>
    <issuerSize><revenueRange>$1,000,001 - $5,000,000</revenueRange></issuerSize>
    <typeOfFiling><newOrAmendment><isAmendment>false</isAmendment></newOrAmendment>
    <dateOfFirstSale><value>2026-11-02</value></dateOfFirstSale></typeOfFiling>
    <offeringSalesAmounts><totalOfferingAmount>Indefinite</totalOfferingAmount>
    <totalAmountSold>12000000</totalAmountSold><totalRemaining>0</totalRemaining>
    </offeringSalesAmounts>
    <investors><totalNumberAlreadyInvested>9</totalNumberAlreadyInvested></investors>
  </offeringData>
</edgarSubmission>"""


async def _run(settings, adapter, handler, capability, options):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await adapter(settings, http).execute(capability, options, request_id="unit")
    finally:
        await http.close()


def test_form_d_facts() -> None:
    facts = parse_form_d(FORM_D)
    assert facts["amount_sold_usd"] == 12_000_000
    assert facts["amount_offered_usd"] == "Indefinite"
    assert facts["revenue_range"] == "$1,000,001 - $5,000,000"
    assert facts["first_sale_date"] == "2026-11-02"
    assert facts["investor_count"] == 9
    assert facts["officers_and_directors"] == [
        {"name": "Ada Park", "roles": ["Executive Officer", "Director"], "title": "CEO"}
    ]


@pytest.mark.parametrize(
    ("issuer", "match"),
    [
        ("ACME ROBOTICS INC", "same_name"),
        ("XYZ VC Acme Robotics-I, LLC", "name_inside_longer_name"),
        ("Unrelated Fund LP", "mentioned_in_filing"),
    ],
)
def test_a_fund_that_borrows_the_name_is_not_the_company(issuer: str, match: str) -> None:
    assert _issuer_match("Acme Robotics", issuer) == match


async def test_form_d_lists_the_company_first_and_survives_one_bad_filing(settings) -> None:
    def hit(name: str, number: int) -> dict:
        adsh = f"0001-26-{number:06d}"
        return {
            "_id": f"{adsh}:primary_doc.xml",
            "_source": {
                "adsh": adsh,
                "ciks": ["0001234567"],
                "display_names": [f"{name}  (CIK 0001234567)"],
                "form": "D",
                "file_date": "2026-11-15",
                "biz_locations": ["Austin, TX"],
                "inc_states": ["DE"],
                "items": ["06B"],
            },
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "efts.sec.gov":
            hits = [hit("SPV Acme Robotics II, LLC", 1), hit("Acme Robotics, Inc.", 2)]
            return httpx.Response(200, json={"hits": {"total": {"value": 2}, "hits": hits}})
        if "000126000001" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=FORM_D)

    result = await _run(
        settings,
        SecFormDAdapter,
        handler,
        "offerings.search",
        FormDSearchInput(query="Acme Robotics"),
    )
    company, vehicle = result.data["filings"]
    assert company["issuer_match"] == "same_name"
    assert company["amount_sold_usd"] == 12_000_000
    assert vehicle["issuer_match"] == "name_inside_longer_name"
    assert "details_error" in vehicle and "amount_sold_usd" not in vehicle
    assert result.primitives[0].attributes["amount_sold_usd"] == 12_000_000


async def test_carriers_search_builds_a_bounded_query(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        assert "`phy_state` = 'OH'" in where
        assert "`power_units`::number >= 10" in where
        assert "`crgo_construct` = 'X'" in where
        assert "`add_date` >= '20260101'" in where
        if request.url.params["$select"].startswith("count"):
            return httpx.Response(200, json=[{"total": "41"}])
        row = {
            "dot_number": "123",
            "legal_name": "BUCKEYE PLUMBING LLC",
            "phy_street": "1 MAIN ST",
            "phy_city": "COLUMBUS",
            "phy_state": "OH",
            "phy_zip": "43004",
            "power_units": "18",
            "total_drivers": "20",
            "hm_ind": "N",
            "add_date": "20260214",
            "mcs150_date": "20260809",
            "status_code": "A",
        }
        return httpx.Response(200, json=[row])

    result = await _run(
        settings,
        FmcsaCensusAdapter,
        handler,
        "carriers.search",
        CarrierSearch(
            name="plumbing",
            state="oh",
            min_trucks=10,
            cargo="construction",
            registered_since="2026-01-01",
        ),
    )
    carrier = result.data["carriers"][0]
    assert result.data["total"] == 41
    assert (carrier["power_units"], carrier["counts_filed"]) == (18, "2026-08-09")
    assert carrier["address"] == "1 MAIN ST, COLUMBUS OH 43004"


@pytest.mark.parametrize("options", [{}, {"cargo": "coal"}, {"min_trucks": 9, "max_trucks": 2}])
def test_carriers_search_needs_a_real_scope(options: dict) -> None:
    with pytest.raises(ValidationError):
        CarrierSearch(**options)


async def test_finder_returns_only_tables_pergamon_can_query(settings) -> None:
    def table(host: str, key: str, columns: list[str]) -> dict:
        return {
            "metadata": {"domain": host},
            "resource": {
                "id": key,
                "name": "Building Permits",
                "columns_field_name": columns,
                "columns_name": columns,
                "columns_datatype": ["Text"] * len(columns),
                "updatedAt": "2026-12-23T00:00:00Z",
            },
        }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    table("data.cityofchicago.org", "ydr8-5enu", ["contractor", ":@region"]),
                    table("data.cityofchicago.org", "aaaa-1111", ["ward"]),
                    table("unknown.example.org", "bbbb-2222", ["contractor"]),
                ]
            },
        )

    result = await _run(
        settings,
        OpenDataFinder,
        handler,
        "datasets.find",
        FindDatasets(query="building permits", column="contractor"),
    )
    (found,) = result.data["datasets"]
    assert found["provider"] == "portal-data-cityofchicago-org"
    assert found["columns"] == [{"id": "contractor", "type": "Text"}]
    assert found["next_call"]["options"]["dataset_id"] == "ydr8-5enu"
    assert result.data["matches_on_unregistered_portals"] == 1
