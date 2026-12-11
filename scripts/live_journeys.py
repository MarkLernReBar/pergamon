"""Outcome checks through real HTTP, stdio and CLI clients. No mock transport."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from live_verify import _free_port, _wait_for_health
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import JsonValue

from pergamon.research import Evidence, RecordCall, SourceResult, Topic

DOI = "10.1038/nature12373"
CASES: dict[Topic, str] = {
    "company": "Apple Inc.",
    "papers": "https://doi.org/" + DOI,
    "public_spending": "broadband",
    "clinical": "asthma",
    "software": "serde",
    "datasets": "climate",
}
REPORT = Path("docs/agent-journeys.json")


def check_source(source: SourceResult) -> None:
    assert source.status == "ok" and source.records, (source.call, source.status, source.error)
    assert source.provenance and source.provenance.attribution and source.provenance.license
    assert source.provenance.source_urls and source.provenance.upstream_status == 200
    assert all("api_key=" not in url for url in source.provenance.source_urls)
    assert all(r.title and r.id and "attributes" not in r.facts for r in source.records)


async def read(
    client: httpx.AsyncClient, calls: list[RecordCall], status: str = "complete", limit: int = 2
) -> Evidence:
    response = await client.post(
        "/v1/records",
        json={
            "calls": [c.model_dump(mode="json", exclude_none=True) for c in calls],
            "limit": limit,
        },
    )
    response.raise_for_status()
    result = Evidence.model_validate(response.json())
    assert result.status == status, [(s.call.provider, s.status, s.error) for s in result.sources]
    return result


async def topics(client: httpx.AsyncClient, report: dict[str, JsonValue]) -> dict[Topic, Evidence]:
    outputs: dict[Topic, Evidence] = {}
    for topic, query in CASES.items():
        payload = {"topic": topic, "query": query, "limit": 2}
        preview = await client.post("/v1/research", json={**payload, "preview": True})
        predicted = Evidence.model_validate(preview.json())
        assert predicted.status == "preview" and all(
            s.status == "ready" and s.provenance is None for s in predicted.sources
        )
        response = await client.post("/v1/research", json=payload)
        response.raise_for_status()
        result = Evidence.model_validate(response.json())
        assert [s.call for s in predicted.sources] == [s.call for s in result.sources]
        for source in result.sources:
            check_source(source)
            assert len(source.records) <= 2
            assert source.provenance and not source.provenance.cache_hit
        assert result.status == "complete"
        outputs[topic] = result
        report[topic] = [
            {
                "provider": s.call.provider,
                "id": s.records[0].id,
                "title": s.records[0].title[:140],
                "url": s.records[0].url,
                "source_urls": s.provenance.source_urls,
                "records": len(s.records),
            }
            for s in result.sources
            if s.provenance
        ]
        print(topic, result.record_count)
    assert len(outputs["papers"].shared_dois[DOI]) == 3
    assert all(
        r.identifiers["doi"].lower() == DOI and "thermometry" in r.title.lower()
        for s in outputs["papers"].sources
        for r in s.records
    )
    award, notice = outputs["public_spending"].sources
    assert award.records[0].facts["recipient_name"] and award.records[0].facts["amount"]
    assert notice.records[0].kind == "document" and notice.records[0].url
    assert outputs["clinical"].sources[0].records[0].identifiers["nct"].startswith("NCT")
    assert any("serde" in r.title.lower() for r in outputs["software"].sources[1].records)
    assert outputs["datasets"].sources[0].records[0].kind == "dataset"
    return outputs


async def company(
    client: httpx.AsyncClient, result: Evidence, report: dict[str, JsonValue]
) -> None:
    gleif, wiki, awards = result.sources
    apple = next(r for r in wiki.records if r.identifiers["wikidata"] == "Q312")
    assert apple.detail and apple.title == "Apple Inc."
    assert all("lei" not in r.identifiers for r in awards.records)
    info = await read(client, [RecordCall.model_validate(apple.detail.model_dump())])
    entity = info.sources[0].records[0]
    lei = entity.identifiers["lei"]
    assert any(r.identifiers["lei"] == lei and r.title == "Apple Inc." for r in gleif.records)
    assert entity.identifiers["cik"] == "0000320193"
    links = [RecordCall.model_validate(c.model_dump()) for c in entity.related]
    assert [c.provider for c in links] == ["gleif", "sec"]
    links[1].options.update(form="10-K", limit=2)
    linked = await read(client, links)
    for source in linked.sources:
        check_source(source)
    registration, filings = linked.sources
    assert registration.records[0].identifiers["lei"] == lei
    assert registration.records[0].title == "Apple Inc."
    assert registration.records[0].facts["headquarters"]
    assert filings.next_call and filings.scope == "recent_submissions"
    more = await read(client, [filings.next_call])
    assert not {r.id for r in filings.records} & {r.id for r in more.sources[0].records}
    filing = filings.records[0]
    assert filing.kind == "filing" and filing.facts["form_type"] == "10-K"
    assert filing.identifiers["cik"] == entity.identifiers["cik"]
    assert filing.url and urlsplit(filing.url).netloc == "www.sec.gov"
    assert filing.url.startswith("https://www.sec.gov/Archives/edgar/data/320193/")
    document = await client.get(
        filing.url,
        headers={"User-Agent": "Pergamon/0.1", "From": os.environ["PERGAMON_CONTACT_EMAIL"]},
    )
    document.raise_for_status()
    assert "Apple Inc." in document.text and "10-K" in document.text
    report["identity"] = {
        "wikidata": entity.url,
        "lei": lei,
        "cik": entity.identifiers["cik"],
        "document": filing.url,
        "filed_at": filing.facts["filed_at"],
        "http": document.status_code,
        "distinct_filings": len(filings.records) + len(more.sources[0].records),
    }
    print("Verified company and filing", filing.url)
    # A prior field trial found this contract by recipient, then lost the identity in detail.
    award_id = "CONT_AWD_HC102822F0982_9700_HC102817D0001_9700"
    checked = await read(
        client,
        [
            RecordCall(
                provider="usaspending", capability="awards.get", options={"award_id": award_id}
            ),
            RecordCall(
                provider="gleif",
                capability="lei-records.get",
                options={"lei": "INR2EJN1ERAN0W5ZP974"},
            ),
        ],
    )
    contract = checked.sources[0].records[0]
    company_record = checked.sources[1].records[0]
    assert contract.identifiers["recipient_uei"] == "FMVPEWNJGLM1"
    assert contract.facts["recipient_name"] == company_record.title == "MICROSOFT CORPORATION"
    assert contract.identifiers["generated_internal_id"] == award_id
    assert "ONE MICROSOFT WAY" in str(company_record.facts["headquarters"]).upper()
    assert "ONE MICROSOFT WAY" in str(contract.facts["recipient_location"]).upper()
    report["recipient"] = {
        "legal_name": company_record.title,
        "award": contract.url,
        "uei": contract.identifiers["recipient_uei"],
        "registry": company_record.url,
    }
    print("Verified award recipient, registry and address")


async def jobs(client: httpx.AsyncClient, report: dict[str, JsonValue]) -> None:
    call = RecordCall(
        provider="greenhouse", capability="jobs.list", options={"board_token": "stripe"}
    )
    full = await client.post("/v1/scrape", json=call.model_dump(exclude={"start"}))
    full.raise_for_status()
    raw = full.json()["primitives"]
    response = await client.post("/v1/records", json={"calls": [call.model_dump()], "limit": 3})
    compact = Evidence.model_validate(response.json()).sources[0]
    check_source(compact)
    assert compact.provenance and compact.provenance.cache_hit and compact.next_call
    assert [r.id for r in compact.records] == [r["id"] for r in raw[:3]]
    assert len(response.content) < len(full.content)
    job = compact.records[0]
    assert job.detail
    follow = await read(
        client,
        [
            compact.next_call,
            RecordCall.model_validate(job.detail.model_dump()),
            RecordCall(provider="missing", capability="jobs.list"),
        ],
        "partial",
        limit=3,
    )
    page, detail, error = follow.sources
    assert [r.id for r in page.records] == [r["id"] for r in raw[3:6]]
    assert detail.records[0].id == job.id and detail.records[0].url == job.url
    assert detail.records[0].facts["description"] and "description" in detail.records[0].shortened
    assert "&lt;" not in str(detail.records[0].facts["description"])
    assert "<div" not in str(detail.records[0].facts["description"])
    assert error.error and error.error.code == "provider_not_found"
    report["jobs"] = {
        "board": call.options["board_token"],
        "total": len(raw),
        "raw_bytes": len(full.content),
        "first_three_bytes": len(response.content),
        "detail": job.url,
        "job_id": job.id,
        "next_page_ids": [r.id for r in page.records],
        "mixed_batch": [s.status for s in follow.sources],
    }
    print("Verified job, pagination, cache and partial failure", len(raw))


async def agent(report: dict[str, JsonValue]) -> None:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pergamon", "mcp", "--compact"]
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert {t.name for t in tools} == {
            "search_capabilities",
            "research",
            "plan",
            "read_records",
            "execute",
        }
        assert all(t.annotations and t.annotations.readOnlyHint for t in tools)
        found = await session.call_tool("search_capabilities", {"query": "Find federal contracts"})
        assert not found.isError and found.structuredContent
        best = found.structuredContent["result"][0]
        assert best["provider"] == "usaspending" and best["capability"] == "awards.search"
        assert "query" in best["input_schema"]["required"]
        result = await session.call_tool(
            "research",
            {"topic": "papers", "query": "climate change", "limit": 2, "providers": ["crossref"]},
        )
        assert not result.isError
        source = Evidence.model_validate(result.structuredContent).sources[0]
        check_source(source)
        first = source.records[0]
        assert first.detail and source.next_call
        retrieved = await session.call_tool(
            "read_records",
            {
                "calls": [
                    first.detail.model_dump(mode="json"),
                    source.next_call.model_dump(mode="json"),
                ]
            },
        )
        detail, page = Evidence.model_validate(retrieved.structuredContent).sources
        check_source(detail)
        check_source(page)
        assert detail.records[0].id == first.id and detail.records[0].title == first.title
        assert first.id not in [r.id for r in page.records]
        report["compact_mcp"] = {
            "tools": [t.name for t in tools],
            "resolved": first.id,
            "link": first.url,
            "next_id": page.records[0].id,
        }
        print("Verified compact MCP search, DOI detail and next page")
    for args, code in [
        (["research", "papers", DOI, "--provider", "crossref"], 0),
        (["records", '{"provider":"missing","capability":"search"}'], 1),
    ]:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pergamon", *args, stdout=asyncio.subprocess.PIPE
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout=60)
        assert process.returncode == code
        cli = Evidence.model_validate_json(output)
        if code == 0:
            assert cli.sources[0].records[0].identifiers["doi"] == DOI
            report["cli_doi"] = DOI
        else:
            assert cli.status == "failed"
            report["cli_error_exit"] = code


async def main() -> None:
    if not os.environ.get("PERGAMON_CONTACT_EMAIL"):
        raise SystemExit("Set PERGAMON_CONTACT_EMAIL for SEC fair access.")
    port = _free_port()
    report: dict[str, JsonValue] = {"started": datetime.now(UTC).isoformat()}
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
        env={
            **os.environ,
            "PERGAMON_REDIS_URL": "",
            "PERGAMON_REQUEST_TIMEOUT_SECONDS": "60",
            "PERGAMON_DEFAULT_CACHE_TTL_SECONDS": "300",
        },
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=75) as client:
            await _wait_for_health(client, "/healthz")
            evaluate = await asyncio.create_subprocess_exec(
                sys.executable, "scripts/verify_discovery.py", str(client.base_url)
            )
            assert await evaluate.wait() == 0
            results = await topics(client, report)
            await company(client, results["company"], report)
            await jobs(client, report)
            missing = await read(
                client,
                [
                    RecordCall(
                        provider="gleif",
                        capability="lei-records.search",
                        options={"query": "zzxyunmatchedpergamon98234", "limit": 1},
                    )
                ],
                "empty",
            )
            assert not missing.record_count and missing.sources[0].provenance
            report["empty"] = missing.sources[0].status
    finally:
        server.terminate()
        await asyncio.wait_for(server.wait(), timeout=10)
    await agent(report)
    report["finished"] = datetime.now(UTC).isoformat()
    REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")  # noqa: ASYNC240
    print("Verified all journeys", REPORT)


if __name__ == "__main__":
    asyncio.run(main())
