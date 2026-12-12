"""Run the real Chicago workflow via MCP and reconcile every page and export."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import sys
from pathlib import Path

from chicago import QUESTION
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextResourceContents
from pydantic import AnyUrl

from pergamon.brief import Brief
from pergamon.exports import ExportRecipe
from pergamon.questions import Report
from pergamon.tables import csv_lines


async def read(client: ClientSession, uri: str) -> str:
    (content,) = (await client.read_resource(AnyUrl(uri))).contents
    assert isinstance(content, TextResourceContents)
    return content.text


async def check(directory: Path, tokens: bool) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "pergamon", "mcp", "--compact", "--ask"],
        cwd=directory,
    )
    async with (
        stdio_client(server) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()
        result = await client.call_tool(
            "ask", {"question": QUESTION, "fresh": True, "max_calls": 60, "view": "brief"}
        )
        assert not result.isError and result.structuredContent
        first = Brief.model_validate(result.structuredContent)
        links = first.resources
        assert first.status == "partial" and links and links.csv
        raw = await read(client, links.report)
        report = Report.model_validate_json(raw)
        assert report.question == QUESTION and report.status == first.status
        assert first.source_calls == len(report.sources)
        assert first.row_count == len(report.rows) > 0
        table = await read(client, links.csv)
        recipe = ExportRecipe.model_validate_json(await read(client, links.recipe))
        assert recipe.operation == "refresh" and recipe.request.previous == report.snapshot
        assert table == "".join(csv_lines(report))
        expected = {row.key: row for row in report.rows}
        assert [r["row_key"] for r in csv.DictReader(io.StringIO(table))] == list(expected)

        seen: set[str] = set()
        fields = 0
        page = first
        for number in range(1, first.pages + 1):
            assert page.resources and page.resources.report == links.report
            assert page.coverage == report.coverage and page.page == number
            assert page.failures == first.failures and page.status == first.status
            for row in page.rows:
                assert row.key not in seen
                seen.add(row.key)
                stored = expected[row.key]
                assert row.links == stored.links and row.gaps == stored.gaps
                assert row.fields.keys() == stored.fields.keys()
                assert row.conflicts.keys() == stored.conflicts.keys()
                pairs = [(cell, stored.fields[name]) for name, cell in row.fields.items()]
                for name, group in row.conflicts.items():
                    pairs.extend(zip(group, stored.conflicts[name], strict=True))
                for current, original in pairs:
                    cited = page.sources[current.source]
                    source = report.sources[original.source]
                    assert cited.provenance == source.provenance
                    assert cited.provider == source.call.provider
                    assert cited.capability == source.call.capability
                    assert current.model_copy(update={"source": original.source}) == original
                    fields += 1
            if number < first.pages:
                assert page.resources.next
                page = Brief.model_validate_json(await read(client, page.resources.next))
            else:
                assert not page.resources.next
        assert seen == set(expected) and await read(client, links.report) == raw
        digest = hashlib.sha256(raw.encode()).hexdigest()
        small = first.model_dump_json(exclude_none=True)
        score = {
            "status": first.status,
            "operators": len(seen),
            "pages": first.pages,
            "checked_cells": fields,
            "calls": first.source_calls,
            "errors": len(first.failures),
            "full_bytes": len(raw.encode()),
            "brief_bytes": len(small.encode()),
            "report_sha256": digest,
            "coverage": first.coverage.model_dump(mode="json"),
        }
        if tokens:
            import tiktoken

            enc = tiktoken.get_encoding("o200k_base")
            score.update(
                full_tokens=len(enc.encode_ordinary(raw)),
                brief_tokens=len(enc.encode_ordinary(small)),
            )
        for name, data in {
            "report.json": raw,
            "table.csv": table,
            "brief.json": small,
            "recipe.json": recipe.model_dump_json(exclude_none=True),
            "summary.json": json.dumps(score, indent=2) + "\n",
        }.items():
            await asyncio.to_thread((directory / name).write_bytes, data.encode())
        print(json.dumps({k: v for k, v in score.items() if k != "coverage"}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New private output directory")
    parser.add_argument("--tokens", action="store_true", help="Requires optional tiktoken")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    asyncio.run(check(args.output.resolve(), args.tokens))
