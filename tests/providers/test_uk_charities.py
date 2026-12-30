"""Scoped UK charity register identities with published trustee, contact and financial fields."""

import os

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.answer import ask
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.questions import AskRequest
from pergamon.research import RecordCall, RecordsRequest, Research


def _search() -> dict:
    return {
        "query": "Harbour Fund",
        "filters": {"country": "sc"},
        "page": 1,
        "next": "https://opencharities.uk/search.json?country=sc&q=Harbour+Fund&page=2",
        "count": 1000,
        "count_capped": True,
        "results": [
            {
                "id": "sc/SC005001",
                "charity_number": "SC005001",
                "country": "sc",
                "name": "Harbour Fund",
                "town": "Edinburgh",
            }
        ],
    }


def _detail() -> dict:
    return {
        "country_code": "SC",
        "name": "Harbour Fund",
        "charity_number": "SC005001",
        "trustees": ["Jane Trustee"],
        "address": "10 High Street",
        "phone": "0131 555 0100",
        "email": "hello@harbour.example",
        "website": "https://harbour.example",
        "latest_income": 250000,
        "date_registered": "2017-01-11",
        "company_number": "SC123456",
        "legal_form": "Trust",
        "status": "Active",
    }


def _app(settings, handler):
    settings.enable_ask = True
    return create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)


def test_scope_survives_detail_and_cursor_with_published_fields(settings):
    def handle(request):
        assert request.url.host == "opencharities.uk"
        if request.url.path == "/search.json":
            assert request.url.params["country"] == "sc"
            return httpx.Response(200, json=_search())
        assert request.url.path == "/sc/SC005001.json"
        return httpx.Response(200, json=_detail())

    with TestClient(_app(settings, handle)) as client:
        search = {
            "provider": "opencharities",
            "capability": "organizations.search",
            "options": {"country": "sc", "query": "Harbour Fund"},
        }
        (source,) = client.post("/v1/records", json={"calls": [search]}).json()["sources"]
        assert source["next_call"]["options"] == dict(search["options"], page=2)
        assert source["page"].get("total") is None and "1,000" in source["limitations"]
        detail = source["records"][0]["detail"]
        assert detail["options"] == {"orgid": "sc/SC005001"}
        search_res = client.post("/v1/scrape", json=search)
        assert search_res.status_code == 200
        assert search_res.json()["data"]["records"][0]["location"] == "Edinburgh"
        detail_res = client.post("/v1/scrape", json={k: detail[k] for k in search})
        assert detail_res.status_code == 200
        detail_rec = detail_res.json()["data"]["record"]
        assert detail_rec["trustees"] == ["Jane Trustee"]
        assert detail_rec["address"] == "10 High Street"
        assert detail_rec["email"] == "hello@harbour.example"
        assert detail_rec["phone"] == "0131 555 0100"
        assert detail_rec["website"] == "https://harbour.example"
        assert detail_rec["latest_income"] == 250000
        for result in (search_res, detail_res):
            (row,) = result.json()["primitives"]
            assert row["kind"] == "organization" and row["jurisdiction"] == "Scotland"
            assert row["url"] == "https://opencharities.uk/sc/SC005001"
        report = client.post(
            "/v1/ask", json={"question": "Scottish charity named Harbour Fund"}
        ).json()
        assert report["status"] == "complete"
        (row,) = report["rows"]
        assert row["links"]["registration"]["status"] == "match"
        assert row["fields"]["identifiers"]["value"]["company_number"] == "SC123456"


@pytest.mark.parametrize(
    "change",
    [
        {"filters": {"country": "ni"}},
        {"query": "Something else"},
        {"error": "Bad filter"},
        {"page": 2},
        {
            "results": [
                {"country": "ew", "charity_number": "5001", "id": "ew/5001", "name": "Harbour Fund"}
            ]
        },
        {"results": None},
    ],
)
def test_wrong_scope_or_rejected_query_is_not_a_successful_empty_search(settings, change):
    def handle(request):
        return httpx.Response(200, json={**_search(), **change})

    with TestClient(_app(settings, handle)) as client:
        evidence = client.post(
            "/v1/ask", json={"question": "Scottish charity named Harbour Fund"}
        ).json()
    assert evidence["status"] == "failed" and not evidence["rows"]
    assert evidence["sources"][0]["error"]["code"] == "upstream_error"


@pytest.mark.parametrize(
    "orgid", ["sc/555555", "ni/SC005001", "ew/../sc/SC005001", "sc/SC005001.json"]
)
def test_numbers_cannot_cross_registries(settings, orgid):
    with TestClient(_app(settings, lambda r: pytest.fail("Unexpected request"))) as client:
        evidence = client.post(
            "/v1/records",
            json={
                "calls": [
                    {
                        "provider": "opencharities",
                        "capability": "organizations.get",
                        "options": {"orgid": orgid},
                    }
                ]
            },
        ).json()
    assert evidence["sources"][0]["error"]["code"] == "invalid_options"


def test_do_not_guess_from_legal_suffix_or_mismatched_registration(settings):
    def handle(request):
        if request.url.path == "/search.json":
            body = _search()
            body["results"][0]["name"] += " Ltd"
            return httpx.Response(200, json=body)
        return httpx.Response(200, json={**_detail(), "charity_number": "SC005002"})

    with TestClient(_app(settings, handle)) as client:
        maybe = client.post(
            "/v1/ask", json={"question": "Scottish charity named Harbour Fund"}
        ).json()
        assert maybe["status"] == "partial" and not maybe["rows"][0]["links"]
        assert maybe["rows"][0]["fields"]["title"]["confidence"] == "candidate"
        bad = client.post("/v1/ask", json={"question": "Scottish charity SC005001"}).json()
        assert bad["status"] == "failed" and not bad["rows"]


@pytest.mark.parametrize("failure", ["get", "search"])
def test_alternate_register_view_is_cited_and_primary_failure_retained(settings, failure):
    def handle(request):
        if request.url.host == "findthatcharity.uk":
            if request.url.path == "/reconcile" and failure == "get":
                return httpx.Response(
                    200, json={"q0": {"result": [{"name": "Harbour Fund", "id": "GB-CHC-220008"}]}}
                )
            return httpx.Response(429, headers={"Retry-After": "90"})
        assert request.url.host == "opencharities.uk"
        if request.url.path == "/search.json":
            return httpx.Response(
                200,
                json={
                    **_search(),
                    "filters": {"country": "ew"},
                    "count": 1,
                    "count_capped": False,
                    "next": None,
                    "results": [
                        {
                            "name": "Harbour Fund",
                            "country": "ew",
                            "charity_number": "220008",
                            "id": "ew/220008",
                        }
                    ],
                },
            )
        assert request.url.path == "/ew/220008.json"
        return httpx.Response(
            200,
            json={
                **_detail(),
                "country_code": "EW",
                "charity_number": "220008",
                "company_number": None,
            },
        )

    with TestClient(_app(settings, handle)) as client:
        report = client.post(
            "/v1/ask",
            json={"question": "Find UK charity Harbour Fund. What is its company number?"},
        ).json()
    assert report["status"] == "partial"
    assert len(report["sources"]) == 3
    assert report["sources"][int(failure == "get")]["error"]["retry_after_seconds"] > 0
    (row,) = report["rows"]
    assert "company_number" in row["gaps"]
    assert row["fields"]["identifiers"]["source"] == 2
    assert row["links"]["registration"]["status"] == "match"
    assert report["sources"][2]["provenance"]["source_urls"] == [
        "https://opencharities.uk/ew/220008.json"
    ]


@pytest.mark.skipif(os.getenv("PERGAMON_LIVE_CHARITIES") != "1", reason="Opt-in UK register reads")
async def test_live_registers_paging_and_recovery():
    app = create_app(Settings(enable_ask=True, redis_url=None))
    async with app.router.lifespan_context(app):
        # Keep the two real hosts. Only the first publisher has an artificially short deadline.
        service = Research(
            app.state.registry,
            app.state.gateway,
            lambda p: 0.02 if p == "uk-findthatcharity" else 20,
        )
        report = await ask(
            service,
            AskRequest(question="Find UK charity Wellcome Trust. When did its registration begin?"),
            "ew",
        )
        assert report.status == "complete"
        assert report.sources[0].error.code == "deadline_exceeded"
        (row,) = report.rows
        assert row.fields["registration_date"].value == "1962-10-04"
        assert row.fields["identifiers"].value["orgid"] == "ew/210183"
        assert row.links["registration"].status == "match"
        for region, question, orgid in (
            ("sc", "Scottish charity named Scottish Wildlife Trust Ltd", "sc/SC005792"),
            ("ni", "Northern Ireland charity NIC101848", "ni/101848"),
        ):
            report = await ask(service, AskRequest(question=question), region)
            assert (
                report.status == "complete"
                and report.rows[0].fields["identifiers"].value["orgid"] == orgid
            )
            assert report.sources[-1].provenance.source_urls == [
                f"https://opencharities.uk/{orgid}.json"
            ]
        current = RecordCall(
            provider="opencharities",
            capability="organizations.search",
            options={"query": "wildlife trust", "country": "sc"},
        )
        seen = set()
        for page in (1, 2):
            (first,) = (
                await service.read(RecordsRequest(calls=[current], limit=20), "page")
            ).sources
            assert first.next_call.start == 20
            (tail,) = (
                await service.read(RecordsRequest(calls=[first.next_call], limit=20), "tail")
            ).sources
            group = first.records + tail.records
            ids = {r.id for r in group}
            assert len(ids) == len(group) == 25 and not ids & seen
            assert all(r.detail.options["orgid"] == r.identifiers["orgid"] for r in group)
            seen.update(ids)
            current = tail.next_call
            assert current.options["page"] == page + 1


@pytest.mark.parametrize(("status", "budget"), [(429, 1), (404, 5), (403, 5)])
def test_recovery_respects_the_call_budget_and_nonretryable_responses(settings, status, budget):
    seen = []

    def handle(request):
        seen.append(request.url.host)
        return httpx.Response(status, headers={"Retry-After": "90"})

    with TestClient(_app(settings, handle)) as client:
        response = client.post(
            "/v1/ask", json={"question": "Look up UK charity number 202918", "max_calls": budget}
        ).json()
    assert seen == ["findthatcharity.uk"]
    assert response["status"] == "failed" and response["sources"][0]["error"]
    assert response["rows"] == []


def test_conflicting_registers_require_clarification_before_read(settings):
    with TestClient(_app(settings, lambda r: pytest.fail("Unexpected request"))) as client:
        response = client.post(
            "/v1/ask", json={"question": "Northern Ireland charity SC005538"}
        ).json()
    assert response["status"] == "clarify" and not response["sources"]
