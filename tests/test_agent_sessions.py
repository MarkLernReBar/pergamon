"""Exercise the public agent flow over the recorded USAC and employer fixtures."""

import csv
import io
import json
import stat
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from test_agent_pipe import TASK
from test_erate import APPLICATIONS, FUNDED, INPUTS, RFP_DOCS, usac_handler

from pergamon.agent import AgentRequest
from pergamon.cli import main
from pergamon.errors import InvalidOptions
from pergamon.local import AsyncLocal, Local


def offline(request):
    pytest.fail(f"Unexpected publisher request to {request.url.host}")


def local(settings, handler=offline):
    return Local(settings=settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def test_agent_resolves_or_clarifies_locally(settings, tmp_path, capsys):
    settings.session_dir = tmp_path
    with local(settings) as client:
        task = "Which schools in Texas requested internet service?"
        need = client.agent({"query": task, "preview": False})
        assert need.status == "clarify"
        assert set(need.plan.workflow.required) == {"funding_year", "start_date", "end_date"}
        prepared = client.agent({"query": task, "inputs": INPUTS, "preview": True})
        assert prepared.preview.status == "preview" and not prepared.preview.sources
        assert prepared.run.preview is False
        assert prepared.preview.recipe.inputs.state == "TX"
        company = client.agent(
            {"query": "Who owns GitHub (LEI 6354003LMZZAKOPXLX69)?", "preview": True}
        )
        assert company.preview.recipe.inputs.lei == "6354003LMZZAKOPXLX69"
        assert company.preview.recipe.workflow == "company"
        assert not list(tmp_path.iterdir())
    assert main(["search", TASK]) == 0
    hit = json.loads(capsys.readouterr().out)[0]
    assert hit["kind"] == "workflow" and hit["plan"]["workflow"]["name"] == "erate"
    assert "pergamon-procurement" in str(hit["plan"]["handoff"])
    assert main(["agent", TASK, "--max-pages", "2", "--preview"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["run_argv"] == ["pergamon", "agent", TASK, "--max-pages", "2", "--run"]
    assert preview["preview"]["recipe"]["limit"] == 20
    export = [
        "agent",
        TASK,
        "--session-dir",
        str(tmp_path / "private"),
        "--max-pages",
        "2",
        "--csv",
        str(tmp_path / "buyers.csv"),
    ]
    assert main([*export, "--preview"]) == 0
    prepared = json.loads(capsys.readouterr().out)
    assert prepared["run_argv"] == ["pergamon", *export, "--run"]
    assert "--csv" in prepared["guidance"] and "reopen_argv" in prepared["guidance"]
    assert not list(tmp_path.iterdir())


def test_resume_branch_and_export_offline(settings, tmp_path, capsys):
    directory = tmp_path / "evidence"
    settings.session_dir = directory
    calls = []
    handler = usac_handler(APPLICATIONS, FUNDED, str(len(APPLICATIONS)), calls)
    with local(settings, handler) as client:
        first = client.agent({"query": TASK, "limit": 3, "preview": False})
        assert first.result.total == 3 and first.next_search
        assert first.status == "partial"
        saved = directory / f"{first.session}.json"
        original = saved.read_bytes()
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        count = len(calls)
    with local(settings, handler) as client:
        preview = client.agent(first.next_search.model_copy(update={"preview": True}))
        assert preview.preview.recipe.inputs.page == 2 and len(calls) == count
        second = client.agent(preview.run)
        assert not any("Continue with" in note for note in second.result.coverage.limitations)
        assert second.session != first.session and second.publisher_pages == 2
        assert second.result.total == len(APPLICATIONS) and second.next_search is None
        assert second.result.erate_totals.applications == len(APPLICATIONS)
        assert second.result.erate_totals.prior_funding_records == len(FUNDED)
        assert second.result.erate_totals.bid_documents == len(RFP_DOCS)
        assert second.evidence_rows == len(APPLICATIONS) + len(FUNDED) + len(RFP_DOCS)
        assert saved.read_bytes() == original
    with local(settings) as client:
        before = client.agent(first.export)
        assert len(list(csv.DictReader(io.StringIO(before.csv)))) == 3
        citation = client.agent(second.citation).detail
        for row in citation.rows:
            for cell in row.fields.values():
                assert citation.sources[cell.source].provenance.source_urls
        with pytest.raises(InvalidOptions):
            client.agent(
                {
                    "topic": "session",
                    "query": second.session,
                    "inputs": {"part": "continue"},
                    "preview": False,
                }
            )
    assert main(["agent", "--session-dir", str(directory), "--session", first.session]) == 3
    early = json.loads(capsys.readouterr().out)
    assert early["continue_argv"] == [*early["reopen_argv"], "--part", "continue", "--run"]
    destination = tmp_path / "buyers.csv"
    read = ["agent", "--session-dir", str(directory), "--session", second.session]
    assert main([*read, "--csv", str(destination)]) in (0, 3)
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["csv_rows"] == len(APPLICATIONS)
    assert Path(receipt["evidence_file"]).is_file()
    buyers = list(csv.DictReader(destination.open()))
    assert len({row["application_key"] for row in buyers}) == len(APPLICATIONS)
    assert sum(int(row["bid_documents"]) for row in buyers) == len(RFP_DOCS)
    assert all(json.loads(row["record_citations"]) for row in buyers)
    assert main([*read, "--csv", str(saved)]) == 2
    assert saved.read_bytes() == original


async def test_agent_refresh_and_in_memory_lifetime(settings):
    jobs = [{"id": i, "title": f"Engineer {i}"} for i in range(7)]
    calls = []

    def board(request):
        calls.append(request)
        return httpx.Response(200, json={"jobs": jobs})

    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(board), resolve_dns=False
    ) as client:
        report = await client.agent(
            {
                "query": "workflow hiring",
                "preview": False,
                "inputs": {"provider": "greenhouse", "board": "stripe"},
            }
        )
        assert report.storage == "memory" and len(report.result.rows) == 5
        last = await client.agent(report.next_page)
        assert len(last.result.rows) == 2 and len(calls) == 1
        jobs[0]["title"] = "Updated role"
        updated = await client.agent(report.refresh)
        assert len(calls) == 2 and updated.changes.changed == [report.result.rows[0].key]
        original = await client.agent(report.citation)
        assert original.detail.rows[0].fields["title"].value == "Engineer 0"
        changes = await client.agent(
            {"topic": "session", "query": updated.session, "inputs": {"part": "changes"}}
        )
        assert changes.changes == updated.changes and len(calls) == 2
    with local(settings) as other:
        with pytest.raises(InvalidOptions):
            other.agent(report.citation)


def test_reject_bad_session_requests_offline(settings, tmp_path):
    settings.session_dir = tmp_path
    with local(settings) as client:
        for token in ["../outside", "a" * 32]:
            with pytest.raises(InvalidOptions):
                client.agent({"topic": "session", "query": token})
        for inputs in [
            {"part": "detail"},
            {"part": "show", "key": "row"},
            {"part": "csv", "path": "x"},
        ]:
            with pytest.raises(ValidationError):
                AgentRequest(topic="session", query="a" * 32, inputs=inputs)
        with pytest.raises(ValidationError):
            client.agent({"query": TASK, "max_pages": 0, "preview": False})


def test_job_answer_carries_the_actual_cited_match(settings):
    from test_hiring_description import ashby

    with local(settings, ashby) as client:
        result = client.agent(
            {
                "query": "Jobs at https://jobs.ashbyhq.com/sample"
                ' that mention "HubSpot to Salesforce"',
                "preview": False,
            }
        )
        [job] = result.result.rows
        quote = job.facts["description_match"]
        assert "HubSpot to Salesforce migration" in quote
        citation = client.agent(result.citation).detail
        field = citation.rows[0].fields["description_match"]
        assert field.value == quote and field.path == "facts.description_match"


def test_failed_page_can_be_resumed_and_refresh_preserves_baseline(settings, tmp_path):
    settings.session_dir = tmp_path
    good = usac_handler(APPLICATIONS, FUNDED, str(len(APPLICATIONS)))

    def broken(request):
        if request.url.params.get("$offset") == "3":
            return httpx.Response(400, json={"error": "unavailable"})
        return good(request)

    with local(settings, broken) as client:
        interrupted = client.agent({"query": TASK, "limit": 3, "max_pages": 2, "preview": False})
        assert interrupted.status == "partial" and interrupted.failure.status == "failed"
        assert interrupted.publisher_pages == 1 and interrupted.result.total == 3
        original = client.agent(interrupted.export).csv
    with local(settings, good) as client:
        recovered = client.agent(interrupted.next_search)
        assert recovered.result.total == len(APPLICATIONS)
        assert recovered.next_search is None
        limited = client.agent(recovered.refresh.model_copy(update={"max_pages": 1}))
        assert limited.changes.unobserved and not limited.changes.removed
    with local(settings, lambda request: httpx.Response(400)) as client:
        failed = client.agent(interrupted.refresh)
        assert failed.status == "failed" and failed.session == interrupted.session
        assert client.agent(interrupted.export).csv == original


async def test_compact_stdio_reads_cli_sessions_without_polling_publishers(settings, tmp_path):
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from pydantic import AnyUrl

    settings.session_dir = tmp_path
    with local(settings, usac_handler(APPLICATIONS, FUNDED, str(len(APPLICATIONS)))) as client:
        saved = client.agent({"query": TASK, "preview": False})
    launcher = StdioServerParameters(
        command=sys.executable,
        args=["-m", "pergamon", "mcp", "--compact"],
        env={"PERGAMON_SESSION_DIR": str(tmp_path)},
    )
    async with stdio_client(launcher) as (r, w), ClientSession(r, w) as mcp:
        await mcp.initialize()
        listing = (await mcp.list_tools()).tools
        assert len(listing) == 8
        assert {tool.name for tool in listing} == {
            "ask",
            "execute",
            "execute_batch",
            "plan",
            "probe_account",
            "read_records",
            "research",
            "search_capabilities",
        }
        assert not next(
            tool for tool in listing if tool.name == "research"
        ).annotations.readOnlyHint
        offline_plan = await mcp.call_tool(
            "research", {"topic": "agent", "query": TASK, "preview": True}
        )
        assert offline_plan.structuredContent["status"] == "preview"
        reopened = await mcp.call_tool("research", {"topic": "session", "query": saved.session})
        result = reopened.structuredContent
        assert result["result"]["total"] == len(APPLICATIONS)
        export = await mcp.call_tool("research", result["export"])
        resource = await mcp.read_resource(AnyUrl(result["csv_uri"]))
        assert export.structuredContent["csv"] == resource.contents[0].text
        assert len(list(csv.DictReader(io.StringIO(resource.contents[0].text)))) == len(
            APPLICATIONS
        )
        citation = await mcp.call_tool("research", result["citation"])
        assert citation.structuredContent["detail"]["key"] == saved.result.rows[0].key
