"""TaskPlan.handoff: the offline next action in the caller's language.

The handoff names an installed guide and carries a CLI argv list and an MCP tool
call that both preview offline. Plans with missing inputs carry the guide only.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.config import Settings
from pergamon.guides import list_skills
from pergamon.mcp_server import build_mcp_server
from pergamon.planning import PlanRequest, build_plan
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.workflows import list_workflows


@pytest.fixture
def registry() -> ProviderRegistry:
    return ProviderRegistry(build_adapters(Settings(), None))


@pytest.fixture
def local(settings):
    def reject(request):
        pytest.fail(f"Unexpected network request during planning: {request.url}")

    settings.contact_email = None
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(reject), resolve_dns=False)
    ) as api:
        yield api


def plan(registry: ProviderRegistry, task: str, **inputs: object):
    return build_plan(registry, PlanRequest(task=task, inputs=inputs), enable_ask=False)


WORKFLOW_SKILLS = {
    "company": "pergamon-company",
    "market": "pergamon-local-business",
    "hiring": "pergamon-hiring",
    "spending": "pergamon-public-spending",
    "financials": "pergamon-company",
    "paper": "pergamon-paper",
    "licenses": "pergamon-local-business",
    "growth-signals": "pergamon-money-workflows",
    "counterparty-risk": "pergamon-money-workflows",
    "property-risk": "pergamon-money-workflows",
    "monitor": "pergamon-ask",
    "erate": "pergamon-procurement",
    "prospect": "pergamon-account-research",
}


def test_every_named_workflow_names_an_installed_guide(registry):
    installed = {skill.name for skill in list_skills()}
    for info in list_workflows():
        prepared = plan(
            registry,
            f"workflow {info.id}",
            **info.example.inputs.model_dump(mode="json", exclude_none=True),
        )
        handoff = prepared.model_dump(mode="json", exclude_none=True)["handoff"]
        assert handoff["skill"] == WORKFLOW_SKILLS[info.id], info.id
        assert handoff["skill_uri"] == f"pergamon://skills/{handoff['skill']}"
        assert handoff["skill"] in installed


def test_ready_workflow_handoff_previews_offline(registry):
    prepared = plan(
        registry,
        "workflow erate",
        state="TX",
        funding_year=2027,
        start_date="2026-12-08",
        end_date="2026-12-14",
    )
    research = prepared.workflow.research
    assert research is not None and research.preview is True
    handoff = prepared.handoff
    assert handoff.skill == "pergamon-procurement"
    assert handoff.skill_uri == "pergamon://skills/pergamon-procurement"
    assert handoff.guidance
    assert handoff.cli_argv == [
        "pergamon",
        "workflow",
        "erate",
        "--inputs",
        json.dumps(research.inputs),
        "--preview",
    ]
    assert handoff.mcp.tool == "research"
    assert handoff.mcp.arguments == {
        **research.model_dump(mode="json", exclude_none=True),
        "view": "brief",
    }
    dumped = json.loads(prepared.model_dump_json(exclude_none=True))["handoff"]
    assert set(dumped) == {"guidance", "skill", "skill_uri", "cli_argv", "mcp"}
    assert "null" not in prepared.model_dump_json(exclude_none=True)


def test_workflow_cli_argv_runs_the_real_cli_offline(tmp_path, capsys, registry):
    prepared = plan(
        registry,
        "workflow erate",
        state="TX",
        funding_year=2027,
        start_date="2026-12-08",
        end_date="2026-12-14",
    )
    argv = prepared.handoff.cli_argv
    assert main(argv[1:]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "preview" and preview["sources"] == []
    assert {call["provider"] for call in preview["calls"]} == {"socrata"}


def test_record_cli_argv_runs_the_real_cli_offline(tmp_path, capsys, registry):
    prepared = plan(registry, "EIN:13-1684331")
    argv = prepared.handoff.cli_argv
    assert argv[:2] == ["pergamon", "records"] and argv[-1] == "--preview"
    assert json.loads(argv[2]) == [
        call.model_dump(mode="json", exclude_none=True) for call in prepared.calls
    ]
    assert main(argv[1:]) == 0
    result = json.loads(capsys.readouterr().out)
    # Ready means locally validated; no publisher was contacted.
    assert result["status"] == "preview"
    assert result["sources"][0]["status"] == "ready"


def _mcp_server(settings, reject):
    settings.enable_ask = False
    state = create_app(
        settings, http_transport=httpx.MockTransport(reject), resolve_dns=False
    ).state
    return build_mcp_server(
        settings=settings,
        http=state.http,
        cache=state.cache,
        registry=state.registry,
        gateway=state.gateway,
        catalog=state.catalog,
        compact=True,
    )


async def _mcp_workflow_and_record_previews(settings):
    def reject(request):
        pytest.fail(f"Unexpected network request during preview: {request.url}")

    server = _mcp_server(settings, reject)
    planned = await server.call_tool(
        "plan",
        {
            "task": "workflow erate",
            "inputs": {
                "state": "TX",
                "funding_year": 2027,
                "start_date": "2026-12-08",
                "end_date": "2026-12-14",
            },
        },
    )
    handoff = planned[1]["handoff"]
    assert handoff["mcp"]["tool"] == "research"
    report = await server.call_tool("research", handoff["mcp"]["arguments"])
    assert report[1]["status"] == "preview" and report[1]["sources"] == []

    identified = await server.call_tool("plan", {"task": "EIN:13-1684331"})
    record_handoff = identified[1]["handoff"]
    assert record_handoff["mcp"]["tool"] == "read_records"
    read = await server.call_tool("read_records", record_handoff["mcp"]["arguments"])
    assert read[1]["status"] == "preview" and read[1]["sources"][0]["status"] == "ready"


def test_mcp_arguments_preview_offline(settings):
    import asyncio

    asyncio.run(_mcp_workflow_and_record_previews(settings))


def test_clarify_and_unmatched_never_offer_an_action(local):
    bids = local.post("/v1/plan", json={"task": "E-rate internet bids", "inputs": {"state": "TX"}})
    handoff = bids.raise_for_status().json()["handoff"]
    assert handoff["skill"] == "pergamon-procurement" and handoff["guidance"]
    assert "cli_argv" not in handoff and "mcp" not in handoff
    unknown = local.post("/v1/plan", json={"task": "workflow unknown"}).raise_for_status().json()
    assert "handoff" not in unknown
    board = local.post("/v1/plan", json={"task": "greenhouse:jobs.list"}).raise_for_status().json()
    assert board["handoff"]["skill"] == "pergamon-hiring"
    assert "cli_argv" not in board["handoff"] and "mcp" not in board["handoff"]
    assert not board["calls"]


def test_identifier_handoff_maps_provider_guides(registry):
    cases = {
        "EIN:13-1684331": "pergamon-nonprofit",
        "LEI:6354003LMZZAKOPXLX69": "pergamon-company",
        "https://doi.org/10.1038/nature12373": "pergamon-paper",
        "NCT00000000": "pergamon-research-data",
        "https://jobs.ashbyhq.com/docplanner": "pergamon-hiring",
        "wikidata:Q42": None,
    }
    for task, skill in cases.items():
        prepared = plan(registry, task)
        assert prepared.calls, task
        handoff = prepared.handoff
        assert (handoff.skill if handoff else None) == skill, task
        if skill:
            assert handoff.skill_uri == f"pergamon://skills/{skill}"
        assert handoff.cli_argv and handoff.mcp
        assert handoff.mcp.arguments["preview"] is True
        assert handoff.mcp.arguments["view"] == "brief"


def test_alternative_route_names_the_alternatives_guide(registry):
    prepared = plan(registry, "alternative to Apollo")
    assert prepared.route == "alternative" and not prepared.calls
    assert prepared.handoff.skill == "pergamon-alternatives"
    assert prepared.handoff.cli_argv is None and prepared.handoff.mcp is None


def test_unmatched_and_unavailable_stay_guidance_only(local):
    blocked = local.post("/v1/plan", json={"task": "CIK:789019"}).raise_for_status().json()
    assert not blocked["calls"] and blocked["candidates"][0]["status"] == "unavailable"
    assert "PERGAMON_CONTACT_EMAIL" in str(blocked)
    assert "handoff" not in blocked or "cli_argv" not in blocked.get("handoff", {})
