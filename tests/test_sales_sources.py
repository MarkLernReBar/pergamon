"""Fleet search, dataset finding and Form D details."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from pergamon.errors import NetworkRefused, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import sales_sources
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
from pergamon.research import RecordCall, _compact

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


def _fact(value: int, start: str, end: str, filed: str = "2026-03-01") -> dict:
    return {"value": value, "start": start, "end": end, "filed": filed, "form": "10-K"}


def test_revenue_skips_quarters_and_labels_a_company_stopped_using() -> None:
    from pergamon.providers.government import annual_revenue

    years = annual_revenue(
        [
            ("Revenues", _fact(72, "2014-02-02", "2015-01-31", "2015-03-13")),
            ("Revenues", _fact(10, "2018-10-01", "2018-12-31")),
            ("NewLabel", _fact(106, "2025-02-02", "2026-01-31")),
            ("NewLabel", _fact(100, "2024-02-04", "2025-02-01", "2025-03-01")),
            ("NewLabel", _fact(101, "2024-02-04", "2025-02-01", "2026-03-01")),
            ("Revenues", _fact(107, "2025-02-02", "2026-01-31")),
        ]
    )
    assert [(y["period_end"], y["revenue"]) for y in years] == [
        ("2026-01-31", 107),
        ("2025-02-01", 101),
        ("2015-01-31", 72),
    ]


def test_sales_with_excise_taxes_are_not_the_revenue() -> None:
    from pergamon.providers.government import annual_revenue

    taxed = "RevenueFromContractWithCustomerIncludingAssessedTax"
    year = ("2025-01-01", "2025-12-31")
    facts = [("Revenues", _fact(100, *year)), (taxed, _fact(120, *year))]
    assert [annual_revenue(some)[0]["revenue"] for some in (facts, facts[1:])] == [100, 120]


async def test_form_d_says_when_only_outside_funds_use_the_name(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "efts.sec.gov":
            return httpx.Response(200, content=FORM_D)
        source = {
            "adsh": "0001-26-000001",
            "ciks": ["0001234567"],
            "display_names": ["ACME ROBOTICS A SERIES OF SOME FUND LLC  (CIK 0001234567)"],
            "form": "D",
            "file_date": "2026-01-02",
            "biz_locations": [],
            "inc_states": [],
            "items": [],
        }
        hits = [{"_id": "0001-26-000001:primary_doc.xml", "_source": source}]
        return httpx.Response(200, json={"hits": {"total": {"value": 1}, "hits": hits}})

    query = FormDSearchInput(query="Acme Robotics")
    result = await _run(settings, SecFormDAdapter, handler, "offerings.search", query)
    assert result.data["filings_under_this_name"] == 0
    assert "Do not report their amounts" in result.data["note"]
    call = RecordCall(provider="sec-form-d", capability="offerings.search")
    facts = _compact(call, result.primitives[0]).facts
    # Short records must still separate the company from funds that use its name.
    assert facts["issuer_match"] != "same_name"
    assert facts["amount_sold_usd"]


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
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        where = request.url.params["$where"]
        assert "`phy_state` = 'OH'" in where
        assert "`power_units`::number >= 10" in where
        assert "`crgo_construct` = 'X'" in where
        assert "`add_date` >= '20260101'" in where
        assert "contains(upper(`legal_name`),'PLUMBING')" in where
        assert "contains(upper(`dba_name`),'PLUMBING')" in where
        assert "$order" not in request.url.params
        assert "email_address" in request.url.params["$select"]
        assert "company_officer_1" in request.url.params["$select"]
        assert "company_officer_2" in request.url.params["$select"]
        row = {
            "dot_number": "123",
            "legal_name": "BUCKEYE PLUMBING LLC",
            "dba_name": "BUCKEYE DRAINS",
            "phy_street": "1 MAIN ST",
            "phy_city": "COLUMBUS",
            "phy_state": "OH",
            "phy_zip": "43004",
            "email_address": "dispatch@buckeye.example",
            "cell_phone": "614-555-0199",
            "power_units": "18",
            "total_drivers": "20",
            "hm_ind": "N",
            "add_date": "20260214",
            "mcs150_date": "20260809",
            "status_code": "A",
            "company_officer_1": "JANE DOE",
            "company_officer_2": "JOHN SMITH",
        }
        return httpx.Response(200, json=[row])

    anon = settings.model_copy(update={"socrata_app_token": None})
    result = await _run(
        anon,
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
    assert calls == 1
    assert result.data["total"] is None
    assert (carrier["power_units"], carrier["counts_filed"]) == (18, "2026-08-09")
    assert carrier["address"] == "1 MAIN ST, COLUMBUS OH 43004"
    assert carrier["company_officer_1"] == "JANE DOE"
    assert carrier["company_officer_2"] == "JOHN SMITH"
    assert carrier["email_address"] == "dispatch@buckeye.example"
    assert carrier["cell_phone"] == "614-555-0199"
    assert carrier["dba_name"] == "BUCKEYE DRAINS"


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


async def test_carriers_search_reads_a_local_copy_without_the_network(settings, tmp_path) -> None:
    pytest.importorskip("duckdb")
    from pergamon.providers.lakehouse import import_fmcsa_fleets

    source = tmp_path / "it's a census.csv"
    source.write_text(
        "DOT_NUMBER,LEGAL_NAME,DBA_NAME,PHY_STATE,POWER_UNITS,STATUS_CODE,"
        "EMAIL_ADDRESS,COMPANY_OFFICER_1,CRGO_CONSTRUCT\n"
        "1,O'BRIEN PLUMBING LLC,,OH,9,A,x@example.org,PAT OBRIEN,X\n"
        "2,BUCKEYE PLUMBING LLC,,OH,18,A,ops@buckeye.example,JANE DOE,X\n"
        "3,CAPITAL HOLDINGS INC,CAPITAL PLUMBING,OH,100,A,,SAM LEE,\n"
        "4,LAKE PLUMBING INC,,MI,50,A,,ALEX KIM,X\n"
        "5,OLD PLUMBING INC,,OH,40,I,,OLD OWNER,X\n",
        encoding="utf-8",
    )
    store = tmp_path / "store"
    receipt = import_fmcsa_fleets(source, store)
    assert receipt["row_count"] == 5

    def offline(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Contacted {request.url}")

    local = settings.model_copy(update={"lakehouse_dir": store})
    search = CarrierSearch(name="plumbing", state="OH", min_trucks=10)
    result = await _run(local, FmcsaCensusAdapter, offline, "carriers.search", search)
    # 100 outranks 18 only when text is compared as a number.
    assert [c["power_units"] for c in result.data["carriers"]] == [100, 18]
    assert result.data["total"] == 2
    assert result.data["local_copy_imported"]
    assert result.data["carriers"][1]["email_address"] == "ops@buckeye.example"
    assert result.data["carriers"][1]["company_officer_1"] == "JANE DOE"

    quoted = CarrierSearch(name="o'brien", state="OH")
    found = await _run(local, FmcsaCensusAdapter, offline, "carriers.search", quoted)
    assert found.data["total"] == 1
    assert found.data["carriers"][0]["email_address"] == "x@example.org"
    assert found.data["carriers"][0]["company_officer_1"] == "PAT OBRIEN"

    (tmp_path / "other.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Not the FMCSA"):
        import_fmcsa_fleets(tmp_path / "other.csv", store)


async def test_carriers_search_sends_the_token_to_the_version_that_accepts_it(settings) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert request.url.path == "/api/v3/views/az4n-8mr2/query.json"
        assert request.headers["x-app-token"] == "free-token"
        query = json.loads(request.content)["query"]
        assert "ORDER BY" not in query
        assert "count(*)" not in query
        assert "email_address" in query.lower()
        assert "company_officer_1" in query
        assert "company_officer_2" in query
        assert query.endswith(
            "WHERE `status_code` = 'A' AND `phy_state` = 'OH' AND `power_units`::number >= 10 "
            "LIMIT 5 OFFSET 5"
        )
        row = {
            "dot_number": "7",
            "legal_name": "ACME",
            "power_units": "12",
            "company_officer_1": "ALEX RIVERA",
        }
        return httpx.Response(200, json=[row])

    token = settings.model_copy(update={"socrata_app_token": "free-token"})
    search = CarrierSearch(state="OH", min_trucks=10, limit=5, offset=5)
    result = await _run(token, FmcsaCensusAdapter, handler, "carriers.search", search)
    assert calls == 1
    assert result.data["total"] is None
    assert result.data["carriers"][0]["power_units"] == 12
    assert result.data["carriers"][0]["company_officer_1"] == "ALEX RIVERA"
    assert "free-token" not in result.model_dump_json()


async def test_carriers_search_opt_in_sort_total_and_dba_filter(settings) -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        queries.append(query)
        if query.startswith("SELECT count(*)"):
            assert "LIMIT" not in query
            return httpx.Response(200, json=[{"total": "3"}])
        assert "contains(upper(`dba_name`),upper('diesel'))" in query
        assert "ORDER BY `power_units`::number DESC NULL LAST,dot_number" in query
        return httpx.Response(
            200,
            json=[{"dot_number": "9", "legal_name": "HOLDINGS LLC", "dba_name": "OHIO DIESEL"}],
        )

    token = settings.model_copy(update={"socrata_app_token": "free-token"})
    search = CarrierSearch(
        dba_name="diesel", state="OH", include_total=True, sort_by_trucks=True, limit=5
    )
    result = await _run(token, FmcsaCensusAdapter, handler, "carriers.search", search)
    assert len(queries) == 2
    assert result.data["total"] == 3
    assert result.data["carriers"][0]["dba_name"] == "OHIO DIESEL"


async def test_a_slow_fleet_register_says_so(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 240
        raise httpx.ReadTimeout("slow", request=request)

    token = settings.model_copy(update={"socrata_app_token": "free-token"})
    with pytest.raises(UpstreamError, match="did not answer within 240 seconds"):
        await _run(token, FmcsaCensusAdapter, handler, "carriers.search", CarrierSearch(state="OH"))


async def test_a_slow_fleet_search_can_be_collected_by_asking_again(settings) -> None:
    release = asyncio.Event()
    sent = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        await release.wait()
        if json.loads(request.content)["query"].startswith("SELECT count(*)"):
            return httpx.Response(200, json=[{"total": "1"}])
        return httpx.Response(200, json=[{"dot_number": "7", "legal_name": "ACME"}])

    patient = settings.model_copy(
        update={"socrata_app_token": "free-token", "slow_search_wait_seconds": 0.05}
    )
    http = HttpGateway(patient, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = FmcsaCensusAdapter(patient, http)
    search = CarrierSearch(state="OH")
    try:
        for _ in range(2):
            with pytest.raises(UpstreamError, match="exactly the same options") as caught:
                await adapter.execute("carriers.search", search, request_id="unit")
            assert caught.value.headers["Retry-After"] == "30"
        release.set()
        result = await adapter.execute("carriers.search", search, request_id="unit")
        assert result.data["count"] == 1
        # Asking again waited on the same search and did not start another.
        assert sent == 1
    finally:
        await http.close()


@pytest.mark.parametrize(
    ("trucks", "drivers", "doubtful"),
    [(100_001, 4, True), (50_001, 0, True), (2465, 1748, False), (77, 25, False), (20, 1, False)],
)
def test_impossible_truck_counts_carry_a_warning(trucks, drivers, doubtful) -> None:
    assert (sales_sources._count_warning(trucks, drivers) is not None) is doubtful


async def test_fleet_results_say_when_counts_look_wrong(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "count(*)" in request.content.decode() + str(request.url):
            return httpx.Response(200, json=[{"total": "1"}])
        row = {"dot_number": "1", "legal_name": "TYPO LANDSCAPING", "status_code": "A"}
        return httpx.Response(200, json=[row | {"power_units": "7000", "total_drivers": "2"}])

    token = settings.model_copy(update={"socrata_app_token": "free-token"})
    result = await _run(
        token, FmcsaCensusAdapter, handler, "carriers.search", CarrierSearch(state="GA")
    )
    assert "filing error" in result.data["carriers"][0]["count_warning"]
    assert "min_drivers" in result.data["note"]
    call = RecordCall(provider="fmcsa-fleets", capability="carriers.search")
    facts = _compact(call, result.primitives[0]).facts
    assert (facts["power_units"], facts["drivers"]) == (7000, 2)
    assert "filing error" in facts["count_warning"]


def _form_d_hits(total: object, *sources: dict, **extra: object) -> dict:
    lists = {name: [] for name in ("ciks", "display_names", "biz_locations", "inc_states", "items")}
    rows = [{"_id": f"{i}:primary_doc.xml", "_source": lists | s} for i, s in enumerate(sources)]
    return {"hits": {"total": {"value": total}, "hits": rows}, **extra}


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "Service unavailable"},
        _form_d_hits(4),
        _form_d_hits(None),
        _form_d_hits(0, timed_out=True),
        _form_d_hits(1, {"company": "Acme Robotics, Inc."}),
    ],
)
async def test_an_unreadable_form_d_search_is_not_an_empty_one(settings, payload) -> None:
    with pytest.raises(UpstreamError, match="not evidence|Expected object"):
        await _run(
            settings,
            SecFormDAdapter,
            lambda request: httpx.Response(200, json=payload),
            "offerings.search",
            FormDSearchInput(query="Acme Robotics"),
        )


async def test_form_d_search_with_no_hits_stays_empty_and_counts_skipped_rows(settings) -> None:
    async def search(payload: dict):
        return await _run(
            settings,
            SecFormDAdapter,
            lambda request: httpx.Response(200, json=payload),
            "offerings.search",
            FormDSearchInput(query="Acme Robotics", include_details=False),
        )

    empty = await search(_form_d_hits(0, timed_out=False))
    assert empty.data["filings"] == [] and empty.data["total_hits"] == 0
    named = {"display_names": ["Acme Robotics, Inc.  (CIK 0001234567)"], "form": "D"}
    partial = await search(_form_d_hits(2, named, {"form": "D"}))
    assert partial.data["filings_under_this_name"] == 1
    assert "1 filings had no issuer name" in partial.data["note"]


def test_a_page_that_is_not_a_form_d_is_an_error() -> None:
    with pytest.raises(UpstreamError, match="layout"):
        parse_form_d(b"<html><body>Moved</body></html>")


def _fleet_handler(rows: object, total: object):
    def handler(request: httpx.Request) -> httpx.Response:
        asked = request.url.params
        counting = "count(" in asked.get("$query", asked.get("$select", ""))
        return httpx.Response(200, json=total if counting else rows)

    return handler


@pytest.mark.parametrize(
    ("rows", "total"),
    [
        ({"message": "Moved"}, [{"total": "3"}]),
        ([], [{"total": "3"}]),
        ([{"usdot": "7", "company": "ACME"}], [{"total": "1"}]),
    ],
)
async def test_an_unreadable_fleet_answer_is_not_an_empty_one(settings, rows, total) -> None:
    search = CarrierSearch(state="OH", include_total=True)
    with pytest.raises(UpstreamError, match="not evidence"):
        await _run(
            settings, FmcsaCensusAdapter, _fleet_handler(rows, total), "carriers.search", search
        )


async def test_fleet_search_keeps_true_empty_answers_and_good_rows(settings) -> None:
    async def run(rows: object, total: object, **options: object):
        search = CarrierSearch(state="OH", include_total=True, **options)
        handler = _fleet_handler(rows, total)
        return await _run(settings, FmcsaCensusAdapter, handler, "carriers.search", search)

    empty = await run([], [{"total": "0"}])
    assert (empty.data["carriers"], empty.data["total"]) == ([], 0)
    past_the_end = await run([], [{"total": "3"}], offset=20)
    assert past_the_end.data["carriers"] == []

    good = {"dot_number": "7", "legal_name": "ACME"}
    partial = await run([good, {"dot_number": "8"}], [{"total": "9"}], limit=2)
    assert partial.data["count"] == 1
    assert "1 companies had no name" in partial.data["note"]
    assert partial.page.next_cursor == "2"
    uncounted = await run([good], {"message": "Moved"})
    assert uncounted.data["total"] is None and "total could not" in uncounted.data["note"]


async def test_finder_tells_a_changed_catalog_from_one_with_no_match(settings) -> None:
    async def find(payload: dict, column: str | None = None):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)

        search = FindDatasets(query="permits", column=column)
        return await _run(settings, OpenDataFinder, handler, "datasets.find", search)

    resource = {"id": "ydr8-5enu", "name": "Permits", "columns_field_name": ["ward"]}
    table = {"metadata": {"domain": "data.cityofchicago.org"}, "resource": resource}
    no_columns = {**table, "resource": {"id": "ydr8-5enu", "name": "Permits"}}
    for payload in (
        {"message": "Moved"},
        {"results": [], "resultSetSize": 12},
        {"results": [{"dataset": "ydr8-5enu"}]},
        {"results": [{"resource": resource}]},
    ):
        with pytest.raises(UpstreamError, match="not evidence"):
            await find(payload)
    with pytest.raises(UpstreamError, match="not evidence"):
        await find({"results": [no_columns]}, column="ward")

    assert (await find({"results": [], "resultSetSize": 0})).data["datasets"] == []
    assert (await find({"results": [table]}, column="contractor")).data["datasets"] == []
    partial = await find({"results": [table, "changed"]})
    (found,) = partial.data["datasets"]
    assert found["columns"] == [{"id": "ward", "type": None}]
    assert "1 tables could not be read" in partial.data["note"]


async def test_finder_asks_the_named_portal_when_the_shared_catalog_is_shut(settings) -> None:
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host == "api.us.socrata.com":
            raise httpx.ProxyError("403 Forbidden", request=request)
        columns = ["contact_1_name"]
        resource = {"id": "ydr8-5enu", "name": "Permits", "columns_field_name": columns}
        table = {"metadata": {"domain": request.url.host}, "resource": resource}
        return httpx.Response(200, json={"results": [table], "resultSetSize": 1})

    async def find(**options):
        search = FindDatasets(**options)
        return await _run(settings, OpenDataFinder, handler, "datasets.find", search)

    result = await find(query="building permits Chicago")
    (found,) = result.data["datasets"]
    assert found["provider"] == "portal-data-cityofchicago-org"
    assert asked == ["api.us.socrata.com", "data.cityofchicago.org"]
    assert "Other places were not searched" in result.data["note"]

    # A column no table has is told apart from a table that does not exist.
    lacking = await find(query="building permits Chicago", column="contractor")
    assert lacking.data["datasets"] == [] and lacking.data["without_column"] == 1
    assert "have no column named contractor" in lacking.data["note"]

    with pytest.raises(NetworkRefused, match="Name a city, county or state"):
        await find(query="building permits")


async def test_finder_puts_the_named_city_before_other_places(settings) -> None:
    """The shared catalog ranks a demolition list elsewhere above the city's own permits."""
    asked = []

    def table(host: str, key: str, title: str) -> dict:
        resource = {"id": key, "name": title, "columns_field_name": ["contact_1_name"]}
        return {"metadata": {"domain": host}, "resource": resource}

    def handler(request: httpx.Request) -> httpx.Response:
        query, host = request.url.params["q"], request.url.params.get("domains")
        asked.append((query, host))
        if host is None:
            found = [table("www.dallasopendata.com", "aaaa-0001", "Demolition List")]
        elif query == "building permits":
            found = [
                table(host, "aaaa-0002", "Time to issue permits"),
                table(host, "aaaa-0003", "Building Permits"),
            ]
        else:
            found = [table(host, "aaaa-0004", "Demolition Notices")]
        return httpx.Response(200, json={"results": found, "resultSetSize": len(found)})

    async def find(**options):
        search = FindDatasets(**options)
        return await _run(settings, OpenDataFinder, handler, "datasets.find", search)

    result = await find(query="Firms that got demolition permits in Chicago last month")
    assert [row["title"] for row in result.data["datasets"]] == [
        "Building Permits",
        "Demolition Notices",
        "Demolition List",
    ]
    assert [item.title for item in result.primitives] == [
        "Building Permits",
        "Demolition Notices",
        "Demolition List",
    ]
    city = "data.cityofchicago.org"
    assert asked[1:] == [("building permits", city), ("demolition permits", city)]

    # A column the city names otherwise must not hide its table.
    marked = await find(query="demolition permits in Chicago", column="contractor")
    assert [row["no_column_named"] for row in marked.data["datasets"]] == ["contractor"] * 2
    assert "contact or applicant" in marked.data["note"]

    asked.clear()
    await find(query="public transportation permits")
    assert len(asked) == 1, "a general word of a portal's name is not a place"
