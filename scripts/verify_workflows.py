"""Run the additional 0.2 workflows through real stdio, HTTP and CLI clients."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import httpx
from live_journeys import CASES, check_source, read
from live_verify import LiveContext, _free_port, _wait_for_health, cases
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pergamon.planning import TaskPlan
from pergamon.research import Evidence, RecordCall, Topic

QUERIES = {
    "organizations": "Paris",
    "places": "Heidelberg",
    "jobs": "Python",
    "tenders": "software",
    "books": "jazz",
    "art": "Monet",
    "literature": "machine learning",
}


async def mcp_trial() -> dict[str, object]:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pergamon", "mcp", "--compact"]
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        planner = next(t for t in tools if t.name == "plan")
        assert (
            planner.outputSchema and planner.annotations and not planner.annotations.openWorldHint
        )
        resources = (await session.list_resources()).resources
        topics = await session.read_resource(next(r.uri for r in resources if r.name == "topics"))
        directory = json.loads(topics.contents[0].text)
        assert set(directory) == set(get_args(Topic)) == set(CASES) | set(QUERIES)
        templates = (await session.list_resource_templates()).resourceTemplates
        template = next(t.uriTemplate for t in templates if t.name == "provider_info")
        detail = await session.read_resource(template.replace("{provider}", "ror"))
        assert json.loads(detail.contents[0].text)["id"] == "ror"
        prompts = (await session.list_prompts()).prompts
        assert any(p.name == "compare_sources" for p in prompts)
        prompt = await session.get_prompt("compare_sources", {"topic": "art", "subject": "Monet"})
        assert "Monet" in prompt.messages[0].content.text
        task = "Look up a ZIP code"
        missing = await session.call_tool("plan", {"task": task})
        assert not missing.isError, missing.content
        incomplete = TaskPlan.model_validate(missing.structuredContent)
        assert set(incomplete.candidates[0].required) == {"country", "postal_code"}
        assert not incomplete.calls
        prepared = await session.call_tool(
            "plan", {"task": task, "inputs": {"country": "us", "postal_code": "90210"}}
        )
        assert not prepared.isError, prepared.content
        calls = prepared.structuredContent["calls"]
        assert len(calls) == 1 and calls[0]["provider"] == "zippopotam"
        places = await session.call_tool("read_records", {"calls": calls})
        source = Evidence.model_validate(places.structuredContent).sources[0]
        check_source(source)
        place = source.records[0]
        assert "Beverly Hills" in place.title and place.related
        weather = await session.call_tool(
            "read_records",
            {"calls": places.structuredContent["sources"][0]["records"][0]["related"]},
        )
        observation = Evidence.model_validate(weather.structuredContent).sources[0]
        check_source(observation)
        assert observation.call.provider == "openmeteo"
        for field in ("latitude", "longitude"):
            assert observation.call.options[field] == place.facts[field]
        assert isinstance(observation.records[0].facts["value"]["temperature_2m"], (float, int))
        assert observation.records[0].facts["unit"] == "°C"
        fahrenheit = await session.call_tool(
            "read_records",
            {
                "calls": [
                    {
                        "provider": "openmeteo",
                        "capability": "forecast.get",
                        "options": {**observation.call.options, "temperature_unit": "fahrenheit"},
                    }
                ]
            },
        )
        converted = Evidence.model_validate(fahrenheit.structuredContent).sources[0]
        check_source(converted)
        assert converted.records[0].facts["unit"] == "°F"
        c = observation.records[0].facts["value"]["temperature_2m"]
        f = converted.records[0].facts["value"]["temperature_2m"]
        assert abs(c * 1.8 + 32 - f) < 0.2
        return {
            "temperature": {"°C": c, "°F": f},
            "topics": list(directory),
            "templates": [template],
            "prompts": [p.name for p in prompts],
            "tools": [t.name for t in tools],
            "missing": incomplete.candidates[0].required,
            "place": place.title,
            "forecast": observation.records[0].facts["value"],
            "sources": [s.provenance.source_urls for s in [source, observation]],
        }


async def cli_trial() -> dict[str, object]:
    async def run(*args: str, stdin: bytes | None = None) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pergamon",
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(proc.communicate(stdin), timeout=60)
        assert proc.returncode == 0, output[:500]
        return output

    prepared = await run("plan", "EIN:13-1684331")
    org = Evidence.model_validate_json(await run("records", "-", stdin=prepared)).sources[0]
    check_source(org)
    record = org.records[0]
    assert "ford foundation" in record.title.casefold()
    assert record.identifiers["ein"].replace("-", "") == "131684331"
    plan = await run(
        "plan",
        "Search Art Institute of Chicago artworks by Monet and open one",
        "--inputs",
        '{"query":"Monet","limit":1}',
    )
    search = await run("records", "-", stdin=plan)
    opened = await run("records", "-", "--follow", "detail", stdin=search)
    artwork = Evidence.model_validate_json(opened).sources[0]
    check_source(artwork)
    art = artwork.records[0]
    assert art.id == Evidence.model_validate_json(search).sources[0].records[0].id
    assert artwork.call.provider == "artic" and "Monet" in str(art.facts["authors"])
    return {
        "title": record.title,
        "ein": record.identifiers["ein"],
        "url": record.url,
        "artwork": {
            "title": art.title,
            "url": art.url,
            "id": art.id,
            "artist": art.facts["authors"],
        },
    }


async def check_topic(client: httpx.AsyncClient, topic: str, query: str) -> list[dict[str, object]]:
    payload = {"topic": topic, "query": query, "limit": 2}
    preview = await client.post("/v1/research", json={**payload, "preview": True})
    expected = Evidence.model_validate(preview.json())
    assert expected.status == "preview", [(s.call, s.error) for s in expected.sources if s.error]
    response = await client.post("/v1/research", json=payload)
    response.raise_for_status()
    result = Evidence.model_validate(response.json())
    assert [s.call for s in result.sources] == [s.call for s in expected.sources]
    print(
        topic,
        [
            (s.call.provider, s.status, s.records[0].title[:45] if s.records else s.error)
            for s in result.sources
        ],
        flush=True,
    )
    assert result.status == "complete", [(s.call, s.error) for s in result.sources if s.error]
    rows = []
    for source in result.sources:
        check_source(source)
        record = source.records[0]
        assert record.url and record.url.startswith(("https://", "http://")), record
        assert len(source.records) <= 2 and source.provenance and not source.provenance.cache_hit
        row = {
            "provider": source.call.provider,
            "title": record.title[:140],
            "url": record.url,
            "id": record.id,
            "upstream": source.provenance.source_urls,
        }
        if record.detail:
            checked = await read(client, [RecordCall.model_validate(record.detail.model_dump())])
            detail = checked.sources[0]
            check_source(detail)
            assert detail.records[0].id == record.id, (record, detail.records[0])
            row["reopened"] = detail.records[0].id
        rows.append(row)
    return rows


async def elevation(client: httpx.AsyncClient) -> dict[str, object]:
    case = next(c for c in cases() if c.provider == "opentopodata")
    body = await LiveContext(client).call(case.provider, case.capability, case.options)
    primitive = body["primitives"][0]
    assert 1450 < primitive["value"] < 1800, primitive
    return {
        "id": primitive["id"],
        "elevation": primitive["value"],
        "sources": body["provenance"]["source_urls"],
        "plan_and_compact": True,
    }


async def filter_jobs(client: httpx.AsyncClient) -> dict[str, object]:
    url = "https://boards.greenhouse.io/stripe"
    planned = (await client.post("/v1/plan", json={"task": url})).json()
    call = planned["calls"][0]
    full = await client.post("/v1/scrape", json=call)
    full.raise_for_status()
    records = full.json()["primitives"]
    wanted = [r["id"] for r in records if "engineer" in r["title"].casefold()]
    assert len(wanted) > 3
    filtered = await read(client, [RecordCall(**call, match_title="Engineer")], limit=3)
    first = filtered.sources[0]
    assert first.page_records == len(records) and first.matched_records == len(wanted)
    second = await read(client, filtered.next_calls, limit=3)
    both = [r.id for page in [filtered, second] for r in page.sources[0].records]
    assert both == wanted[:6] and second.sources[0].provenance.cache_hit
    return {
        "board": url,
        "total": len(records),
        "matching": len(wanted),
        "first_six": both,
        "raw_bytes": len(full.content),
        "compact_bytes": len(filtered.model_dump_json(exclude_none=True).encode()),
    }


async def main() -> None:
    report = {"started": datetime.now(UTC).isoformat()}
    failures = []

    async def capture(label, job):
        try:
            report[label] = await job
            print("PASS", label, flush=True)
        except Exception as error:
            print("FAIL", label, repr(error)[:750], flush=True)
            failures.append(error)

    await capture("mcp", mcp_trial())
    await capture("cli", cli_trial())
    port = _free_port()
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "uvicorn",
        "pergamon.app:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
        env={**os.environ, "PERGAMON_REDIS_URL": ""},
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:
            await _wait_for_health(client, "/healthz")
            for topic, query in QUERIES.items():
                await capture(topic, check_topic(client, topic, query))
            await capture("title_filter", filter_jobs(client))
            await capture("elevation", elevation(client))
    finally:
        server.terminate()
        await asyncio.wait_for(server.wait(), timeout=10)
    if failures:
        raise ExceptionGroup("Incomplete live workflows", failures)
    report["finished"] = datetime.now(UTC).isoformat()
    Path("docs/expanded-workflows.json").write_text(json.dumps(report, indent=2) + "\n")  # noqa: ASYNC240


if __name__ == "__main__":
    asyncio.run(main())
