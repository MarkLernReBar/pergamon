from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.config import Settings
from pergamon.mappers_government import gleif_records, usaspending_awards
from pergamon.mappers_jobs import greenhouse_jobs
from pergamon.mappers_web import wikidata_entities
from pergamon.research import ResearchRequest, plan


def test_research_preview_is_local_and_checks_configured_aliases(settings):
    calls = []

    def reject(request):
        calls.append(request)
        raise AssertionError(request)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(reject), resolve_dns=False)
    ) as api:
        preview = api.post(
            "/v1/research", json={"topic": "company", "query": " Acme ", "preview": True}
        )
        assert preview.json()["status"] == "preview"
        assert preview.json()["sources"][0]["call"]["options"] == {
            "query": "Acme",
            "limit": 3,
            "field": "entity.legalName",
        }
        for invalid in (["not-a-source"], ["gleif", "gleif"], []):
            response = api.post(
                "/v1/research", json={"topic": "company", "query": "Acme", "providers": invalid}
            )
            assert response.status_code == 422
        for provider, field, choices in [
            ("socrata", "site", settings.socrata_sites),
            ("feeds", "feed", settings.feed_sites),
            ("ckan", "site", settings.ckan_sites),
            ("wordpress", "site", settings.wordpress_sites),
            ("oai", "site", settings.oai_sites),
        ]:
            caps = api.get(f"/v1/providers/{provider}/capabilities").json()["capabilities"]
            assert any(
                c["input_schema"]["properties"].get(field, {}).get("enum") == sorted(choices)
                for c in caps
            )
        calls_payload = [
            {
                "provider": "socrata",
                "capability": "datasets.search",
                "options": {"site": "wa", "query": "parks"},
            },
            {"provider": "sec", "capability": "filings.search", "options": {"identifier": "AAPL"}},
            {
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": "books", "limti": 2},
            },
        ]
        result = api.post("/v1/records", json={"preview": True, "calls": calls_payload}).json()
        assert result["status"] == "failed"
        errors = [s["error"] for s in result["sources"]]
        assert errors[0]["details"]["choices"] == sorted(settings.socrata_sites)
        assert "PERGAMON_CONTACT_EMAIL" in errors[1]["message"]
        assert errors[2]["details"]["unknown"] == ["limti"]
        assert api.post("/v1/records", json={"calls": calls_payload * 7}).status_code == 422
    assert not calls


def test_doi_requires_exact_match_and_no_name_join(settings):
    def handle(request):
        assert request.url.host == "api.crossref.org"
        return httpx.Response(
            200, json={"message": {"DOI": "10.1000/unrelated", "title": ["Same"]}}
        )

    request = ResearchRequest(topic="papers", query="https://doi.org/10.1000/Wanted")
    calls = plan(request).calls
    assert calls[0].capability == "works.get" and calls[0].options == {"doi": "10.1000/wanted"}
    assert all(c.require_doi == "10.1000/wanted" for c in calls)
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        result = api.post(
            "/v1/research", json={**request.model_dump(), "providers": ["crossref"]}
        ).json()
        assert result["status"] == "empty" and not result["record_count"]
        assert result["sources"][0]["excluded"] == 1 and not result["shared_dois"]


def test_unknown_claims_are_not_identity_links():
    def claim(value, rank="normal"):
        return {"rank": rank, "mainsnak": {"datavalue": {"value": value}}}

    data = {
        "entity": {
            "id": "Q1",
            "claims": {
                "P5531": [claim("123"), claim("456")],
                "P1278": [claim("X" * 20, "deprecated"), claim("invalid")],
            },
        }
    }
    assert wikidata_entities("wikidata", "entities.get", data, {})[0].identifiers == {
        "wikidata": "Q1"
    }


def test_company_evidence_retains_both_addresses_and_nested_award_fields():
    entity = gleif_records(
        "gleif",
        "lei-records.get",
        {
            "record": {
                "id": "abc",
                "attributes": {
                    "entity": {
                        "legalName": {"name": "Acme"},
                        "legalAddress": {"addressLines": ["Agent Street"]},
                        "headquartersAddress": {"addressLines": ["Main St"], "city": "Boston"},
                    }
                },
            }
        },
        {},
    )[0]
    assert entity.location == "Agent Street" and entity.headquarters == "Main St, Boston"
    award = usaspending_awards(
        "usaspending",
        "awards.get",
        {
            "award": {
                "generated_unique_award_id": "CONT_TEST",
                "piid": "TEST",
                "total_obligation": 0,
                "recipient": {
                    "recipient_name": "Acme",
                    "recipient_uei": "RECIPIENT",
                    "location": {"address_line1": "Main St", "city_name": "Boston"},
                },
                "awarding_agency": {"toptier_agency": {"name": "Federal Agency"}},
                "period_of_performance": {"start_date": "2021-05-09"},
            }
        },
        {},
    )[0]
    assert award.recipient_name == "Acme" and award.recipient_location == entity.headquarters
    assert award.identifiers["recipient_uei"] == "RECIPIENT" and award.amount == 0
    assert award.awarding_agency == "Federal Agency" and award.start_date.year == 2021
    assert award.url.endswith("/CONT_TEST")


def test_greenhouse_decodes_description_and_distinguishes_dates():
    job = greenhouse_jobs(
        "greenhouse",
        "jobs.get",
        {
            "job": {
                "content": "&lt;p&gt;Sales&lt;/p&gt;",
                "updated_at": "2026-11-09",
                "first_published": "2026-09-18",
            }
        },
        {},
    )[0]
    assert job.description == "Sales" and job.posted_at.month == 9 and job.updated_at.month == 11


def test_keys_never_in_citations_and_cache_only_after_configuration(settings, monkeypatch):
    monkeypatch.setenv("PERGAMON_NPS_API_KEY", "private+key")
    calls = []

    def handle(request):
        calls.append(request)
        assert request.url.params["api_key"] == "private+key"
        assert "From" not in request.headers
        return httpx.Response(
            200, json={"data": [{"parkCode": "yell", "fullName": "Yellowstone"}], "total": "1"}
        )

    cfg = settings.model_copy(update={"contact_email": "sec@example.org"})
    with TestClient(
        create_app(cfg, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        call = {
            "provider": "nps",
            "capability": "parks.search",
            "options": {"query": "yellowstone"},
        }
        for cached in (False, True):
            result = api.post("/v1/scrape", json=call)
            assert result.status_code == 200
            assert "private" not in result.text and "api_key" not in result.text
            assert result.json()["provenance"]["cache_hit"] is cached
        monkeypatch.delenv("PERGAMON_NPS_API_KEY")
        assert api.post("/v1/scrape", json=call).status_code == 503
    assert len(calls) == 1


def test_cli_saved_calls_preview(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    path = tmp_path / "inputs.json"
    path.write_text(
        json.dumps(
            [
                {
                    "provider": "crossref",
                    "capability": "works.get",
                    "options": {"doi": "10.1038/nature12373"},
                }
            ]
        )
    )
    assert main(["records", str(path), "--preview"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "preview"


async def test_deadline_preserves_completed_sibling(settings: Settings):
    async def slow(request):
        await asyncio.sleep(0.3)
        return httpx.Response(503)

    config = settings.model_copy(update={"request_timeout_seconds": 0.05})
    app = create_app(config, http_transport=httpx.MockTransport(slow), resolve_dns=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as api,
    ):
        result = (
            await api.post(
                "/v1/records",
                json={
                    "calls": [
                        {"provider": "feeds", "capability": "feeds.list"},
                        {
                            "provider": "crossref",
                            "capability": "works.search",
                            "options": {"query": "test"},
                        },
                    ]
                },
            )
        ).json()
        assert result["status"] == "partial" and result["record_count"] > 0
        assert result["sources"][1]["error"]["code"] == "deadline_exceeded"
