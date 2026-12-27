from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, ProviderNotConfigured, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import government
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


async def _recalls(settings, handler, **options: object):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(OpenFDAAdapter(settings, http), "recalls.search", options)
    finally:
        await http.close()


async def test_openfda_recalls_by_company_state_and_date(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["search"] == (
            'recalling_firm:"Example" AND recalling_firm:"Foods" AND state:"WI" AND '
            'classification.exact:"Class I" AND report_date:[20260101 TO 20261231]'
        )
        assert request.url.params["sort"] == "report_date:desc"
        meta = {"last_updated": "2026-12-16", "results": {"total": 1}}
        row = {"recalling_firm": "Example Foods, Inc.", "recall_number": "F-1"}
        return httpx.Response(200, json={"meta": meta, "results": [row]})

    options = {
        "category": "food",
        "company": 'Example "Foods',
        "state": "wi",
        "recall_class": "I",
        "reported_from": "2026-01-01",
        "reported_to": "2026-12-31",
    }
    result = await _recalls(settings, handler, **options)
    assert (result.data["total"], result.data["last_updated"]) == (1, "2026-12-16")
    assert "meat, poultry and egg" in result.data["note"]


async def test_openfda_recalls_come_newest_first_unless_asked(settings) -> None:
    sorts: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sorts.append(request.url.params.get("sort"))
        meta = {"results": {"total": 1}}
        return httpx.Response(200, json={"meta": meta, "results": [{"recall_number": "F-1"}]})

    await _recalls(settings, handler, category="drug")
    await _recalls(settings, handler, category="drug", search="reason_for_recall:glass")
    await _recalls(settings, handler, category="drug", search="glass", order="relevance")
    assert sorts == ["report_date:desc", "report_date:desc", None]


async def test_openfda_recalls_by_kind_of_food(settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["search"])
        rows = [
            {"recalling_firm": "Example Bakery, Inc.", "city": "Peoria", "event_id": "1"},
            {"recalling_firm": "Example Bakery, Inc.", "city": "Peoria", "event_id": "1"},
            {"recalling_firm": "Example Imports", "city": "Skokie", "event_id": "2"},
        ]
        return httpx.Response(200, json={"meta": {"results": {"total": 3}}, "results": rows})

    options = {"category": "food", "state": "IL"}
    result = await _recalls(settings, handler, **options, food_type="bakery")
    assert "product_description:(bread OR breads OR " in asked[0]
    assert 'AND NOT product_description:("ice cream")' in asked[0]
    assert " OR recalling_firm:(bakery OR bakeries OR " in asked[0]
    assert asked[0].endswith(') AND state:"IL"')
    assert [row["food_type_match"] for row in result.data["results"]] == [
        "company name",
        "company name",
        "product",
    ]
    assert [(one["company"], one["recalls"]) for one in result.data["companies"]] == [
        ("Example Bakery, Inc.", 1),
        ("Example Imports", 1),
    ]
    assert "goes by words" in result.data["note"]
    await _recalls(settings, handler, **options, product_any=["rye bread", "bagels"])
    assert asked[1] == 'product_description:("rye bread" OR "bagels") AND state:"IL"'
    with pytest.raises(ValidationError, match="needs category food"):
        await _recalls(settings, handler, category="drug", food_type="bakery")
    with pytest.raises(ValidationError, match="at least one word"):
        await _recalls(settings, handler, category="food", product_any=["bread", "--"])


@pytest.mark.parametrize("field", ["company", "product", "reason", "city"])
async def test_openfda_refuses_a_filter_without_a_word(settings, field: str) -> None:
    # The filter would vanish, and every recall would look like this company's.
    with pytest.raises(ValidationError, match="at least one word"):
        await _recalls(settings, lambda _: httpx.Response(500), category="food", **{field: "--"})


async def test_openfda_no_match_is_zero_and_a_foreign_404_is_an_error(settings) -> None:
    def reply(body: object):
        return lambda _: httpx.Response(404, json=body)

    none = {"error": {"code": "NOT_FOUND", "message": "No matches found!"}}
    result = await _recalls(settings, reply(none), category="device", search="x")
    assert (result.data["results"], result.data["total"]) == ([], 0)
    for body in ({"error": "gone"}, ["gone"], {"error": {"code": "NOT_FOUND", "message": "Path"}}):
        with pytest.raises(UpstreamError):
            await _recalls(settings, reply(body), category="device", search="x")


def _award(number: str, end: str | None, **over: object) -> dict[str, object]:
    return {"Award ID": number, "End Date": end, "generated_internal_id": f"CONT_{number}", **over}


async def _awards(settings, handler, **options: object):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(USAspendingAdapter(http), "awards.search", options)
    finally:
        await http.close()


async def test_usaspending_new_awards_by_industry_and_place(settings) -> None:
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        if request.url.path.endswith("_count/"):
            return httpx.Response(200, json={"results": {"contracts": 4, "grants": 0}})
        row = _award(
            "A-1",
            "2027-01-31",
            **{
                "NAICS": {"code": "561720", "description": "JANITORIAL SERVICES"},
                "Primary Place of Performance": {
                    "city_name": "DALLAS",
                    "state_code": "TX",
                    "zip5": "75216",
                    "country_name": "UNITED STATES",
                },
                "Recipient Location": None,
            },
        )
        return httpx.Response(200, json={"results": [row], "page_metadata": {"hasNext": True}})

    result = await _awards(
        settings,
        handler,
        naics_codes=["561720"],
        psc_codes=["s201"],
        performed_in=[{"state": "TX"}],
        new_awards_only=True,
        end_date="2026-12-25",
        include_total=True,
        limit=1,
    )
    (_, body), (_, counted) = seen
    assert body["filters"] == counted["filters"]
    assert body["filters"]["naics_codes"] == {"require": ["561720"]}
    assert body["filters"]["psc_codes"] == ["S201"]
    assert body["filters"]["place_of_performance_locations"] == [{"country": "USA", "state": "TX"}]
    assert body["filters"]["time_period"] == [
        {"start_date": "2026-09-26", "end_date": "2026-12-25", "date_type": "new_awards_only"}
    ]
    (award,) = result.data["awards"]
    assert award["Primary Place of Performance"] == "DALLAS, TX 75216"
    assert award["award_url"] == "https://www.usaspending.gov/award/CONT_A-1"
    assert result.data["total"] == 4
    assert result.page.next_cursor == "2"
    assert "90 days late" in result.data["note"]


async def test_usaspending_contracts_that_end_soon(settings) -> None:
    pages = [
        [_award("late", "2030-01-01"), _award("b", "2027-03-01"), _award("a", "2027-02-01")],
        [_award("gone", "2026-12-31"), _award("old", "2020-01-01")],
        [_award("unread", "2019-01-01")],
    ]
    asked: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert (body["sort"], body["order"], body["limit"]) == ("End Date", "desc", 100)
        assert "date_type" not in body["filters"]["time_period"][0]
        asked.append(body["page"])
        rows = pages[body["page"] - 1]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": True}})

    options = {"naics_codes": ["5617"], "ends_from": "2027-01-01", "ends_to": "2027-06-30"}
    result = await _awards(settings, handler, limit=1, **options)
    assert [row["Award ID"] for row in result.data["awards"]] == ["a"]
    assert result.data["total"] == 2
    assert result.page.next_cursor == "2"
    assert asked == [1, 2]
    result = await _awards(settings, handler, limit=1, page=2, **options)
    assert [row["Award ID"] for row in result.data["awards"]] == ["b"]
    assert result.page.next_cursor is None
    with pytest.raises(InvalidOptions, match="too many"):
        await _awards(
            settings,
            lambda _: httpx.Response(
                200,
                json={"results": [_award("x", "2040-01-01")], "page_metadata": {"hasNext": True}},
            ),
            **options,
        )


async def test_usaspending_checks_replies_and_options(settings) -> None:
    for body in ({"detail": "moved"}, {"results": [], "page_metadata": None}):
        with pytest.raises(UpstreamError):
            await _awards(settings, lambda _, b=body: httpx.Response(200, json=b), query="roads")
    for bad in (
        {},
        {"naics_codes": ["56172"]},
        {"psc_codes": ["S20"]},
        {"query": "x", "ends_to": "2020-01-01"},
        {"query": "x", "start_date": "2026-02-01", "end_date": "2026-01-01"},
    ):
        with pytest.raises(ValidationError):
            USAspendingSearchOptions.model_validate(bad)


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


async def test_usaspending_asks_the_usual_spellings_and_says_how_near_a_name_is(settings) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        rows = [
            _award("A-1", None, **{"Recipient Name": "B & F SAMPLE COMPANY"}),
            _award("A-2", None, **{"Recipient Name": "ELM HOLDINGS LLC"}),
        ]
        return httpx.Response(200, json={"results": rows, "page_metadata": {"hasNext": False}})

    result = await _awards(settings, handler, recipient_search_text=["B. & F. SAMPLE CO"])
    (body,) = bodies
    asked = body["filters"]["recipient_search_text"]
    assert {"B. & F. SAMPLE CO", "B & F SAMPLE CO", "B&F SAMPLE CO"} <= set(asked)
    assert len(asked) <= 10
    assert [award["name_match"] for award in result.data["awards"]] == [
        "same_but_ending_or_short_form",
        "found_by_parent_or_other_name",
    ]
    assert "candidate" in result.data["name_note"]


async def test_usaspending_tries_again_without_the_legal_ending(settings) -> None:
    asked: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["filters"]["recipient_search_text"])
        rows = [_award("A-1", None, **{"Recipient Name": "ELM SAMPLE LLC"})]
        found = rows if len(asked) == 2 else []
        return httpx.Response(200, json={"results": found, "page_metadata": {"hasNext": False}})

    result = await _awards(settings, handler, recipient_search_text=["Elm Sample, Inc."])
    assert len(asked) == 2 and "ELM SAMPLE" in asked[1]
    assert result.data["count"] == 1


async def test_usaspending_filters_by_agency(settings) -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("toptier_agencies/"):
            agency = {"agency_name": "Department of Samples", "abbreviation": "DOX"}
            return httpx.Response(200, json={"results": [agency]})
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [], "page_metadata": {"hasNext": False}})

    await _awards(settings, handler, agency="dox")
    assert seen[0]["filters"]["agencies"] == [
        {"type": "awarding", "tier": "toptier", "name": "Department of Samples"}
    ]


@pytest.mark.parametrize("names", [1, 3, 6, 10])
def test_many_names_leave_room_for_few_spellings(names: int) -> None:
    asked = [f"J.B. Oak & Elm Brothers Company {number}" for number in range(names)]
    searched = government._recipient_names(asked)
    assert set(asked) <= {*searched} and len(searched) <= 10
