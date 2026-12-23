"""Check on every portal that a filter really filters.

For each portal that returns rows: read its columns, read a few rows, take a value from one of
them, ask for only that value, and confirm that every row returned has it. Then try a range or
text filter, which some CKAN portals turn off.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from pergamon.config import Settings
from pergamon.errors import PergamonError
from pergamon.http import HttpGateway
from pergamon.providers.portals import (
    DescribeQuery,
    PortalAdapter,
    Publisher,
    RowQuery,
    publishers,
)
from pergamon.providers.table_query import Filter


def usable(rows: list[dict]) -> tuple[str, str] | None:
    """A short plain text cell, which reads the same in every platform's filter."""
    for row in rows:
        for column, value in row.items():
            if (
                isinstance(value, str)
                and 2 <= len(value) <= 60
                and value == value.strip()
                and value.isprintable()
                and not value.replace(".", "").replace("-", "").isdigit()
                and not value[:4].isdigit()
                and not column.startswith((":", "_"))
            ):
                return column, value
    return None


async def check(adapter: PortalAdapter, pub: Publisher) -> dict[str, str]:
    key = str(pub.sample)
    row = {"provider": pub.id, "platform": pub.platform, "describe": "", "exact": "", "text": ""}

    async def step(name: str, call) -> dict | None:  # type: ignore[no-untyped-def]
        try:
            async with asyncio.timeout(60):
                data = (await call).data
            return data if isinstance(data, dict) else None
        except (PergamonError, TimeoutError) as exc:
            row[name] = f"failed: {getattr(exc, 'message', 'timed out')[:140]}"
            return None

    described = await step(
        "describe",
        adapter.execute("datasets.describe", DescribeQuery(dataset_id=key), request_id="c"),
    )
    if described is not None:
        row["describe"] = "passed" if described.get("columns") else "failed: no columns"
    first = await step(
        "exact", adapter.execute("records.query", RowQuery(dataset_id=key), request_id="c")
    )
    if first is None:
        return row
    found = usable([r for r in first["records"] if isinstance(r, dict)])
    if found is None:
        row["exact"] = row["text"] = "skipped: no short text cell"
        return row
    column, value = found
    for name, op, probe in (("exact", "eq", value), ("text", "starts_with", value[:2])):
        try:
            query = RowQuery(
                dataset_id=key, filters=[Filter(column=column, op=op, value=probe)], limit=10
            )
        except ValueError as exc:
            row[name] = f"skipped: {str(exc)[:60]}"
            continue
        data = await step(name, adapter.execute("records.query", query, request_id="c"))
        if data is None:
            continue
        cells = [str(r.get(column)) for r in data["records"]]
        right = all(
            c == value if op == "eq" else c.casefold().startswith(probe.casefold()) for c in cells
        )
        row[name] = "passed" if cells and right else f"wrong: {len(cells)} rows, all match {right}"
    return row


async def run(limit: int | None) -> list[dict[str, str]]:
    settings = Settings()
    http = HttpGateway(settings)
    chosen = [p for p in publishers() if p.sample][:limit]
    slots = asyncio.Semaphore(40)

    async def one(pub: Publisher) -> dict[str, str]:
        async with slots:
            return await check(PortalAdapter(http, pub), pub)

    try:
        return list(await asyncio.gather(*(one(p) for p in chosen)))
    finally:
        await http.close()


def summary(rows: list[dict[str, str]]) -> str:
    lines = [
        f"## Portal filters · {datetime.now(UTC).date()} · {len(rows)} portals",
        "",
        "| Platform | Portals | Describe | Exact filter | Text filter |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for platform in sorted({r["platform"] for r in rows}):
        part = [r for r in rows if r["platform"] == platform]
        cells = [str(sum(r[k] == "passed" for r in part)) for k in ("describe", "exact", "text")]
        lines.append(f"| {platform} | {len(part)} | {' | '.join(cells)} |")
    for step in ("describe", "exact", "text"):
        reasons = Counter(
            f"{r['platform']}: {r[step].replace(r['provider'], '…')[:110]}"
            for r in rows
            if r[step] != "passed"
        )
        lines += ["", f"### Not passed · {step}"]
        lines += [f"- {n} × {reason}" for reason, n in reasons.most_common(14)]
    wrong = [r for r in rows if "wrong" in r["exact"] or "wrong" in r["text"]][:25]
    lines += ["", "### Wrong rows"]
    lines += [f"- {r['provider']} · {r['exact']} · {r['text']}" for r in wrong]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = asyncio.run(run(args.limit))
    if args.output:
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        args.output.write_text(text, encoding="utf-8")
    print(summary(rows))


if __name__ == "__main__":
    main()
