"""Repeat a release's operation trials, starting with an uncached agent request."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import TypeAdapter, ValidationError
from questions import Wire, server

from pergamon import __version__
from pergamon.contracts import ExecuteResponse
from pergamon.providers.public_filings import DATASET_URL
from pergamon.research import Evidence

sys.path.insert(0, str(Path(__file__).parents[1]))
from export_checks import DOCS, Trial, TrialInput  # noqa: E402
from verify_parity import check_record_counts  # noqa: E402

INPUTS = {
    path.parent.name: path for path in DOCS.glob("benchmarks/*/operation-trials.json")
}
TRIALS = TypeAdapter(list[Trial])


async def repeat(client: httpx.AsyncClient, wire: Wire, case: TrialInput) -> Trial:
    wire.hosts.clear()
    wire.successful.clear()
    wire.guard = case.mode == "snapshot"
    started = time.monotonic()
    stamp = datetime.now(UTC)
    call = case.model_dump(mode="json", include={"provider", "capability", "options"})
    try:
        response = await client.post("/v1/records", json={"calls": [call], "limit": 3})
        report = Evidence.model_validate_json(response.raise_for_status().content)
        (source,) = report.sources
        if source.error:
            raise ValueError(source.error.code)
        p = source.provenance
        if not (
            report.status == "complete"
            and source.records
            and p
            and not p.cache_hit
            and p.attribution
            and p.source_urls
            and source.call.provider == case.provider
            and source.call.capability == case.capability
        ):
            raise ValueError("incomplete_evidence")
        if wire.guard:
            if not any(u.startswith(DATASET_URL + "/tree/") for u in p.source_urls):
                raise ValueError("missing_snapshot_reference")
        elif any((url, p.upstream_status) not in wire.successful for url in p.source_urls):
            raise ValueError("unobserved_source")
        before = len(wire.hosts)
        raw = await client.post("/v1/scrape", json=call)
        full = ExecuteResponse.model_validate_json(raw.raise_for_status().content)
        check_record_counts(full)
        if not wire.guard and not full.provenance.cache_hit:
            raise ValueError("repeat_missed_cache")
        if before != len(wire.hosts) or full.provenance.source_urls != p.source_urls:
            raise ValueError("sources_changed")
        if source.page_records != len(full.primitives) or [
            (row.id, row.title, row.kind) for row in source.records
        ] != [(row.id, row.title, row.kind) for row in full.primitives[:3]]:
            raise ValueError("record_mismatch")
        return Trial(
            version=__version__,
            checked_at=stamp,
            route="compact",
            mode=case.mode,
            provider=case.provider,
            capability=case.capability,
            options=case.options,
            passed=True,
            fetched_at=p.fetched_at,
            records=len(source.records),
            first_id_sha256=hashlib.sha256(source.records[0].id.encode()).hexdigest(),
            url=p.source_urls[0],
            http=None if wire.guard else p.upstream_status,
            requests=len(wire.hosts),
            total_ms=round(1000 * (time.monotonic() - started)),
        )
    except (httpx.HTTPError, AssertionError, ValidationError, ValueError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        return Trial(
            version=__version__,
            checked_at=stamp,
            route="compact",
            mode=case.mode,
            provider=case.provider,
            capability=case.capability,
            options=case.options,
            passed=False,
            failure=reason,
            requests=len(wire.hosts),
            total_ms=round(1000 * (time.monotonic() - started)),
        )


async def run(cases: Sequence[TrialInput]) -> list[Trial]:
    results = []
    async with server(False) as (client, wire):
        for case in cases:
            result = await repeat(client, wire, case)
            print(result.key, result.failure or f"{result.records} records", flush=True)
            results.append(result)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", choices=sorted(INPUTS), default="0.7")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", nargs="+", metavar="PROVIDER:OPERATION")
    args = parser.parse_args()
    if args.output.resolve() in {path.resolve() for path in INPUTS.values()}:
        parser.error("Use a separate file to preserve the original runs")
    samples = TRIALS.validate_json(INPUTS[args.release].read_bytes())
    examples = {sample.key: sample for sample in samples}
    if unknown := set(args.only or ()) - examples.keys():
        parser.error(f"No trials in {args.release} for {', '.join(sorted(unknown))}")
    if not examples:
        parser.error(f"No trials in {args.release}")
    chosen = [item for key, item in examples.items() if not args.only or key in args.only]
    results = asyncio.run(run(chosen))
    args.output.write_bytes(TRIALS.dump_json(results, indent=2, exclude_none=True) + b"\n")
    return int(not all(row.passed for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
