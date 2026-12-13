"""Probe the public examples through a new local gateway. Report failures before exiting."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
from additions import LIBRARY, PUBLIC, Check, check
from live_verify import cases
from pydantic import BaseModel, ConfigDict, model_validator
from questions import server

from pergamon import __version__


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    checked_at: datetime
    checks: list[Check]

    @model_validator(mode="after")
    def complete(self) -> Report:
        expected = LIBRARY | PUBLIC
        if (
            len(self.checks) != len(expected)
            or {(row.provider, row.capability) for row in self.checks} != expected
        ):
            raise ValueError("Incomplete or duplicate operation samples")
        for row in self.checks:
            if row.passed and not (
                row.hosts
                and row.fetched_at
                and row.records
                and row.body_sha256
                and row.elapsed_ms is not None
                and row.cached_ms is not None
                and not row.error
            ):
                raise ValueError("Passing sample lacks fresh or cached evidence")
        return self

    def summary(self) -> str:
        lines = [
            f"## Pergamon {self.version} · {self.checked_at.date()} UTC",
            "Each example must return the expected fields and reuse the cached evidence.",
            "A single sample does not establish uptime or general answer accuracy.",
            "",
            "| Operation | Result | Records | Fresh ms | Cached ms |",
            "| --- | --- | ---: | ---: | ---: |",
        ]
        for row in sorted(self.checks, key=lambda r: (not r.passed, r.elapsed_ms or 0)):
            status = "Passed" if row.passed else "Failed"
            lines.append(
                f"| {row.provider}:{row.capability} | {status} | {row.records} | "
                f"{row.elapsed_ms if row.elapsed_ms is not None else '—'} | "
                f"{row.cached_ms if row.cached_ms is not None else '—'} |"
            )
        return "\n".join(lines) + "\n"


async def probe() -> Report:
    samples = [case for case in cases() if (case.provider, case.capability) in LIBRARY | PUBLIC]
    results = []
    async with server(False) as (gateway, _):
        with httpx.Client(base_url=gateway.base_url, timeout=100, trust_env=False) as client:
            for case in samples:
                results.append(await asyncio.to_thread(check, client, case))
    return Report(version=__version__, checked_at=datetime.now(UTC), checks=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(probe())
    args.output.write_text(report.model_dump_json(indent=2, exclude_none=True) + "\n")
    print(report.summary())
    raise SystemExit(0 if all(row.passed for row in report.checks) else 1)
