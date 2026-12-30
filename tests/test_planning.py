from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main


@pytest.fixture
def local(settings):
    def reject(request):
        pytest.fail(f"Unexpected network request during planning: {request.url}")

    settings.contact_email = None
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(reject), resolve_dns=False)
    ) as api:
        yield api


def test_planning_repairs_and_executes_only_valid_inputs(local):
    task = "jobs on Greenhouse"
    missing = local.post("/v1/plan", json={"task": task}).json()
    assert not missing["calls"] and missing["question_status"] == "clarify"
    exact_missing = local.post("/v1/plan", json={"task": "greenhouse:jobs.list"}).json()
    assert not exact_missing["calls"]
    assert exact_missing["candidates"][0]["required"] == ["board_token"]
    invalid = local.post("/v1/plan", json={"task": task, "inputs": {"board_toke": "stripe"}}).json()
    assert not invalid["calls"] and "board_toke" in invalid["candidates"][0]["problems"][0]
    valid = local.post("/v1/plan", json={"task": task, "inputs": {"board_token": "stripe"}}).json()
    assert valid["calls"][0]["options"] == {"board_token": "stripe"}
    blocked = local.post("/v1/plan", json={"task": "CIK:789019"}).json()
    assert not blocked["calls"] and blocked["candidates"][0]["status"] == "unavailable"
    assert "PERGAMON_CONTACT_EMAIL" in str(blocked)
    assert local.post("/v1/plan", json={"task": "   "}).status_code == 422


@pytest.mark.parametrize(
    ("task", "status", "hint"),
    [
        ("Find the latest annual report filing for MSFT.", "clarify", "form"),
        ("Get the most recent annual filing for Nike.", "clarify", "form"),
        ("Pull the latest annual report for Costco.", "clarify", "form"),
        ("Show the latest annual report that IBM filed with the SEC.", "clarify", "form"),
        ("What's the latest annual report on file for the ticker V?", "clarify", "form"),
        ("Who publishes the app whose App Store ID is 570060128?", "clarify", "country"),
        ("Which charity holds 846213079?", "clarify", "register"),
        ("Which company is registered under number 407318295?", "clarify", "register"),
        ("Look up the organization with identifier 923456781.", "clarify", "register"),
        ("How many stars does the app with ID 570060128 have in the App Store?",
         "clarify", "country"),
        ("Give me my bank account balance.", "unsupported", "public"),
        ("CIK:789019", "unavailable", "configuration"),
        ("Who made a zindle?", "review", "lookup"),
    ],
)
def test_local_decisions_preserve_reason_without_offering_a_read(local, task, status, hint):
    result = local.post("/v1/plan", json={"task": task, "as_question": True})
    plan = result.raise_for_status().json()
    assert plan["question_status"] == status and not plan["calls"]
    assert hint in plan["guidance"].lower()
    if status in {"clarify", "unsupported"}:
        assert not plan["candidates"]
    if status == "unavailable":
        assert "PERGAMON_CONTACT_EMAIL" in str(plan["candidates"])


def test_per_request_question_opt_in_does_not_enable_execution(settings):
    def reject(request):
        pytest.fail(f"Unexpected network request during planning: {request.url}")

    query = {"task": "EIN:13-1684331"}
    settings.enable_ask = False
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(reject), resolve_dns=False)
    ) as disabled:
        default = disabled.post("/v1/plan", json=query).raise_for_status().json()
        assert "question_status" not in default
        response = disabled.post("/v1/plan", json={**query, "as_question": True})
        annotated = response.raise_for_status().json()
        assert annotated.pop("question_status") == "ready"
        assert annotated == default and annotated["calls"][0]["options"]["ein"] == "131684331"
        assert disabled.post("/v1/plan", json=query).json() == default
        assert disabled.post("/v1/plan", json={**query, "as_question": "false"}).status_code == 422
        assert disabled.post("/v1/ask", json={"question": query["task"]}).status_code == 404


def test_app_publisher_lookup_preserves_the_named_country(local):
    request = {"task": "Who publishes App Store ID 570060128 in Canada?", "as_question": True}
    plan = local.post("/v1/plan", json=request).raise_for_status().json()
    (app,) = plan["calls"]
    assert plan["question_status"] == "ready" and app["provider"] == "itunes"
    assert app["options"] == {"country": "CA", "app_id": 570060128}


def test_cli_local_question_status_and_ready_plan_roundtrip(tmp_path, capsys):
    assert main(["plan", "--ask", "Which charity holds 846213079?"]) == 1
    assert json.loads(capsys.readouterr().out)["question_status"] == "clarify"
    assert main(["plan", "--ask", "Q312"]) == 0
    path = tmp_path / "plan.json"
    path.write_text(capsys.readouterr().out)
    assert json.loads(path.read_text())["question_status"] == "ready"
    assert main(["records", str(path), "--preview"]) == 0
    assert json.loads(capsys.readouterr().out)["sources"][0]["status"] == "ready"


@pytest.mark.parametrize(
    ("reference", "provider", "field", "expected"),
    [
        ("https://github.com/astral-sh/uv", "github", "repo", "uv"),
        ("https://job-boards.greenhouse.io/stripe/jobs/123", "greenhouse", "job_id", 123),
        ("PMID: 23903748", "pubmed", "pmid", "23903748"),
        ("https://www.wikidata.org/wiki/Q312", "wikidata", "id", "Q312"),
        ("https://orcid.org/0000-0002-1825-0097", "orcid", "orcid", "0000-0002-1825-0097"),
        ("NCT04280705", "clinicaltrials", "nct_id", "NCT04280705"),
        ("LEI: INR2EJN1ERAN0W5ZP974", "gleif", "lei", "INR2EJN1ERAN0W5ZP974"),
    ],
)
def test_prepare_reference_roundtrips(local, reference, provider, field, expected):
    result = local.post("/v1/plan", json={"task": reference}).json()
    assert result["route"] == "identifier"
    (call,) = result["calls"]
    assert call["provider"] == provider and call["options"][field] == expected
    assert (
        local.post("/v1/records", json={"calls": [call], "preview": True}).json()["status"]
        == "preview"
    )


def test_plan_identifies_the_reporter_and_edition_without_guessing_the_record(local):
    cases = local.post("/v1/plan", json={"task": "347 U.S. 483"}).raise_for_status().json()
    assert cases["route"] == "identifier"
    (call,) = cases["calls"]
    assert (call["provider"], call["capability"]) == ("us-reports", "cases.search")
    assert call["options"] == {"volume": 347, "first_page": 483}
    edition = "6a09041b-0f79-3278-88d9-0552dd28d37f"
    record = local.post("/v1/plan", json={"task": f"https://musicbrainz.org/release/{edition}"})
    (release,) = record.raise_for_status().json()["calls"]
    assert (release["provider"], release["capability"]) == ("musicbrainz", "releases.get")
    assert release["options"] == {"mbid": edition}


def test_no_url_proxy_or_ambiguous_identifiers(local):
    for value in [
        "https://github.com.invalid/org/repo",
        "https://github.com/org/repo?key=x",
        "123456",
        "https://unknown.test/doi",
        "https://musicbrainz.org/release/6a09041b-0f79-3278-88d9-0552dd28d37f?track=1",
        "book a flight to Lisbon",
    ]:
        result = local.post("/v1/plan", json={"task": value}).json()
        assert result["route"] == "unmatched" and not result["calls"]
    bad_pmid = local.post("/v1/plan", json={"task": "PMID:abc"}).json()
    assert not bad_pmid["calls"] and bad_pmid["question_status"] == "clarify"
    mismatch = local.post("/v1/plan", json={"task": "Q312", "inputs": {"id": "Q1"}}).json()
    assert not mismatch["calls"]


def test_pipe_doi_plan_to_records(tmp_path, capsys):
    assert main(["plan", "https://doi.org/10.1038/nature12373"]) == 0
    path = tmp_path / "plan.json"
    path.write_text(capsys.readouterr().out)
    assert main(["records", str(path), "--preview"]) == 0
    sources = json.loads(capsys.readouterr().out)["sources"]
    assert len(sources) == 3 and all(
        s["call"]["require_doi"] == "10.1038/nature12373" for s in sources
    )


def test_filter_precedes_local_paging_and_preserves_provenance(settings):
    def handle(request):
        assert dict(request.url.params) == {"search": "audio", "limit": "10"}
        return httpx.Response(
            200,
            json=[
                {"id": "team/" + name, "tags": ["audio"]}
                for name in ("other", "Speech1", "misc", "speech2")
            ],
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        call = {
            "provider": "huggingface",
            "capability": "models.search",
            "options": {"query": "audio"},
            "match_title": "speech",
        }
        result = api.post("/v1/records", json={"calls": [call], "limit": 1}).json()
        first = result["sources"][0]
        assert first["page_records"] == 4 and first["matched_records"] == 2
        assert first["records"][0]["url"] == "https://huggingface.co/team/Speech1"
        assert result["next_calls"] == [{**call, "start": 1}]
        next_page = api.post("/v1/records", json={"calls": result["next_calls"]}).json()
        assert next_page["sources"][0]["provenance"]["cache_hit"]
        assert next_page["sources"][0]["records"][0]["title"] == "team/speech2"
        assert not next_page["next_calls"]


def test_retry_batch_keeps_only_retryable_calls(settings):
    def handle(request):
        return httpx.Response(503, json={"error": "down"})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        call = {
            "provider": "huggingface",
            "capability": "spaces.search",
            "options": {"query": "audio"},
        }
        result = api.post(
            "/v1/records", json={"calls": [call, {**call, "provider": "unknown"}]}
        ).json()
        assert result["status"] == "failed" and result["retry_calls"] == [{**call, "start": 0}]


def test_planner_uses_inputs_within_provider_and_respects_exact_operations(local):
    task = "Search Art Institute of Chicago artworks by Monet and open one"
    response = local.post("/v1/plan", json={"task": task, "inputs": {"query": "Monet"}}).json()
    assert response["calls"] == [
        {
            "provider": "artic",
            "capability": "artworks.search",
            "options": {"query": "Monet"},
            "start": 0,
        }
    ]
    for operation in ["artic:artworks.get", "artic:artworks.missing"]:
        error = local.post(
            "/v1/plan", json={"task": operation, "inputs": {"query": "Monet"}}
        ).json()
        assert not error["calls"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("EIN:13-1684331", {"ein": "131684331"}),
        ("SIREN:180089047", {"siren": "180089047"}),
        ("orgnr:923609016", {"organisation_number": "923609016"}),
        ("https://ror.org/052gg0110", {"ror_id": "052gg0110"}),
        ("https://openlibrary.org/works/OL35623W", {"work_id": "OL35623W"}),
        ("https://openalex.org/W2741809807", {"id": "W2741809807"}),
    ],
)
def test_registry_references(local, value, expected):
    result = local.post("/v1/plan", json={"task": value}).json()
    assert result["route"] == "identifier" and result["calls"][0]["options"] == expected


def test_zero_rows_never_become_an_envelope_record(settings):
    def handle(request):
        return httpx.Response(200, json={"meta": {"total": 0}, "data": []})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        call = {
            "provider": "fdic-banks",
            "capability": "institutions.search",
            "options": {"name": "ZzxxyyNoSuchBankClaimTest", "limit": 2},
        }
        original = api.post("/v1/scrape", json=call).json()
        assert original["data"]["count"] == 0 and original["primitives"] == []
        evidence = api.post("/v1/records", json={"calls": [call]}).json()
        assert evidence["status"] == "empty" and evidence["record_count"] == 0
        assert evidence["sources"][0]["provenance"]["cache_hit"]


def test_compact_weather_carries_upstream_units_and_geonames_link(settings):
    def handle(request):
        if request.url.host.startswith("geocoding"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": 2907911, "name": "Heidelberg", "latitude": 49.4, "longitude": 8.7}
                    ]
                },
            )
        assert request.url.params["temperature_unit"] == "fahrenheit"
        return httpx.Response(
            200,
            json={"current_units": {"temperature_2m": "°F"}, "current": {"temperature_2m": 68.6}},
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as api:
        response = api.post(
            "/v1/research",
            json={"topic": "places", "query": "Heidelberg", "providers": ["openmeteo"]},
        ).json()
        place = response["sources"][0]["records"][0]
        assert place["url"] == "https://www.geonames.org/2907911/"
        related = place["related"][0]
        assert related["options"] == {"latitude": 49.4, "longitude": 8.7}
        related["options"]["temperature_unit"] = "fahrenheit"
        result = api.post("/v1/records", json={"calls": [related]}).json()
        facts = result["sources"][0]["records"][0]["facts"]
        assert facts["unit"] == facts["dimensions"]["units"]["temperature_2m"] == "°F"


def test_cli_selects_exact_followup_and_rejects_ambiguous_results(tmp_path, capsys):
    calls = [
        {"provider": "wikidata", "capability": "entities.get", "options": {"id": key}}
        for key in ("Q1", "Q2")
    ]
    records = [
        {"id": key, "title": key, "kind": "entity", "facts": {}, "related": [call]}
        for key, call in zip(("one", "two"), calls, strict=True)
    ]
    output = tmp_path / "input.json"
    output.write_text(
        json.dumps(
            {
                "status": "complete",
                "record_count": 2,
                "shared_dois": {},
                "sources": [{"status": "ok", "call": calls[0], "records": records}],
                "next_calls": [calls[1]],
            }
        )
    )
    args = ["records", str(output), "--preview", "--follow"]
    assert main([*args, "related"]) == 2
    assert "--record" in capsys.readouterr().err
    assert main([*args, "related", "--record", "one"]) == 0
    assert json.loads(capsys.readouterr().out)["sources"][0]["call"]["options"] == {"id": "Q1"}
    assert main([*args, "next"]) == 0
    assert json.loads(capsys.readouterr().out)["sources"][0]["call"]["options"] == {"id": "Q2"}
    assert main([*args, "retry"]) == 2


def test_registry_live_cases_cover_every_capability_and_configured_alias(monkeypatch, local):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from live_verify import AUTH_CASES, cases, expansion_cases

    registry = local.app.state.registry
    expected = {(a.provider_id, c.id) for a in registry.all() for c in a.descriptor.capabilities}
    all_cases = [(c.provider, c.capability) for c in cases()] + list(AUTH_CASES)
    assert set(all_cases) == expected
    assert {c for c in all_cases if all_cases.count(c) > 1} == {
        ("feeds", "feed.read"),
        ("business-licenses", "businesses.search"),
        ("public-news", "news.search"),
        ("us-bank-charters", "institutions.search"),
        ("employer-pages", "jobs.list"),
        ("dbnomics", "observations.get"),
        ("rental-managers", "managers.search"),
    }
    for provider, capability, field in [
        ("public-news", "news.search", "source"),
        ("business-licenses", "businesses.search", "site"),
        ("us-bank-charters", "institutions.search", "state"),
        ("employer-pages", "jobs.list", "employer"),
        ("dbnomics", "observations.get", "series_id"),
        ("rental-managers", "managers.search", "registry"),
    ]:
        _, cap = registry.capability(provider, capability)
        options = cap.input_model.model_json_schema()["properties"][field]["enum"]
        assert set(options) == {
            c.options[field] for c in cases()
            if c.provider == provider and c.capability == capability
        }
    for case in expansion_cases():
        assert case.capability in registry.get(case.provider).primitive_capabilities()
        plan = local.post(
            "/v1/plan", json={"task": case.provider + ":" + case.capability, "inputs": case.options}
        ).json()
        (call,) = plan["calls"]
        assert call["provider"] == case.provider and call["capability"] == case.capability
        assert call["options"] == case.options


def test_plan_prepares_an_offline_workflow_or_names_what_is_missing(local):
    def plan(task, **inputs):
        return (
            local.post("/v1/plan", json={"task": task, "inputs": inputs}).raise_for_status().json()
        )

    bids = plan("E-rate internet bids", state="TX")
    assert bids["route"] == "workflow" and bids["question_status"] == "clarify"
    assert set(bids["workflow"]["required"]) == {"funding_year", "start_date", "end_date"}
    assert "research" not in bids["workflow"] and bids["calls"] == []
    invalid = plan("workflow erate", state="tx")
    assert "state" in invalid["workflow"]["problems"][0]
    assert "research" not in invalid["workflow"]
    ready = plan(
        "workflow erate",
        state="TX",
        funding_year=2027,
        start_date="2026-12-08",
        end_date="2026-12-14",
    )
    assert ready["workflow"]["research"]["inputs"]["page"] == 1
    assert ready["workflow"]["research"]["preview"] is True
    assert plan("workflow unknown")["route"] == "unmatched"


def test_hiring_workflow_never_guesses_a_board_or_phrase(local):
    def plan(task, **inputs):
        data = (
            local.post("/v1/plan", json={"task": task, "inputs": inputs}).raise_for_status().json()
        )
        return data["workflow"]

    task = 'Search job descriptions for "HubSpot to Salesforce"'
    assert set(plan(task + " at Docplanner")["required"]) == {"provider", "board"}
    board = " on https://jobs.ashbyhq.com/docplanner"
    assert plan("Search job descriptions" + board)["required"] == ["description"]
    ambiguous = plan(task + board, provider="ashby", board="another")
    assert "research" not in ambiguous and "board" in ambiguous["required"]
    assert plan(task + board)["research"] == {
        "topic": "workflow",
        "query": "hiring",
        "preview": True,
        "inputs": {
            "provider": "ashby",
            "board": "docplanner",
            "description": "HubSpot to Salesforce",
        },
    }


def test_cli_prepares_portable_recipe_for_preview(monkeypatch, capsys):
    import io
    import sys

    task = (
        'Search job descriptions for "HubSpot to Salesforce" on https://jobs.ashbyhq.com/docplanner'
    )
    assert main(["plan", task, "--recipe"]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(capsys.readouterr().out))
    assert main(["workflow", "--recipe", "-", "--preview"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview" and preview["sources"] == []
    assert preview["calls"][0]["match_description"] == "HubSpot to Salesforce"
