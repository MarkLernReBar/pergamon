"""Score Pergamon on 200 sales questions across 20 industries.

Three separate measures, because one number would hide the weak spots:

- coverage: does Pergamon have a source for the fact? Read from the labels in questions.json.
- finding: does the tool search return a right source in its top three? Runs offline.
- live: does the example call return the expected field from the publisher? Needs ``--live``.

A live pass means a value came back. It does not prove the value is accurate.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, model_validator

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.errors import PergamonError, ProviderNotConfigured
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

HERE = Path(__file__).resolve().parent


class Call(BaseModel, extra="forbid"):
    provider: str
    capability: str
    options: dict[str, JsonValue]


class Question(BaseModel, extra="forbid"):
    id: str = Field(pattern=r"^s\d{3}$")
    industry: str
    kind: Literal["lookup", "find"]
    question: str = Field(min_length=10)
    fact: str
    answer: Literal["full", "partial", "gap"]
    routes: list[str]
    call: Call | None
    expect: list[str]
    note: str | None

    @model_validator(mode="after")
    def check_label(self) -> Question:
        if (self.answer == "gap") != (not self.routes):
            raise ValueError(f"{self.id}: only a gap may omit routes")
        if self.answer != "full" and not self.note:
            raise ValueError(f"{self.id}: say what is missing")
        if self.answer == "full" and self.call is None:
            raise ValueError(f"{self.id}: a full answer needs a runnable call")
        if self.call and not self.expect:
            raise ValueError(f"{self.id}: name the field that proves the answer")
        return self


class Outcome(BaseModel):
    id: str
    industry: str
    question: str
    answer: str
    top_three: list[str]
    found: bool | None
    live: Literal["passed", "empty", "failed", "not_run"] = "not_run"
    detail: str | None = None
    value: str | None = Field(default=None, description="What came back, for a person to check")


def load() -> list[Question]:
    rows = TypeAdapter(list[Question]).validate_json((HERE / "questions.json").read_bytes())
    if len({r.question for r in rows}) != len(rows) or len({r.id for r in rows}) != len(rows):
        raise ValueError("Duplicate question")
    return rows


def dig(data: JsonValue, path: str) -> JsonValue:
    for part in path.split("."):
        if isinstance(data, list):
            data = data[int(part)] if int(part) < len(data) else None
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


async def evaluate(live: bool, only: str | None = None) -> list[Outcome]:
    # Without a contact address SEC refuses to answer, so the offline check supplies one.
    settings = Settings() if live else Settings(contact_email="offline@example.org")
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    outcomes = []
    try:
        for q in load():
            if only and only not in (q.id, q.industry):
                continue
            hits = [f"{p}:{c}" for p, c in registry.rank_capabilities(q.question, limit=3)]
            row = Outcome(
                id=q.id,
                industry=q.industry,
                question=q.question,
                answer=q.answer,
                top_three=hits,
                found=bool(set(hits) & set(q.routes)) if q.routes else None,
            )
            for route in q.routes:
                provider, capability = route.split(":")
                registry.capability(provider, capability)
            if q.call:
                request = ExecuteRequest(**q.call.model_dump())
                try:
                    registry.validate(request)
                except ProviderNotConfigured as exc:
                    row.live, row.detail = "failed" if live else "not_run", exc.message
                    outcomes.append(row)
                    continue
                if live:
                    try:
                        async with asyncio.timeout(60):
                            result = await gateway.execute(request, request_id=q.id)
                        data = result.model_dump(mode="json")["data"]
                        missing = [p for p in q.expect if not dig(data, p)]
                        row.live = "empty" if missing else "passed"
                        row.value = json.dumps([dig(data, p) for p in q.expect])[:160]
                        row.detail = f"no value at {', '.join(missing)}" if missing else None
                    except (PergamonError, TimeoutError) as exc:
                        row.live = "failed"
                        row.detail = getattr(exc, "message", "timed out")[:300]
            outcomes.append(row)
    finally:
        await http.close()
    return outcomes


def summary(rows: list[Outcome]) -> str:
    answers = Counter(r.answer for r in rows)
    routed = [r for r in rows if r.found is not None]
    ran = [r for r in rows if r.live != "not_run"]
    lines = [
        f"## {len(rows)} sales questions · {datetime.now(UTC).date()}",
        f"- Coverage: {answers['full']} full, {answers['partial']} partial, {answers['gap']} gaps",
        f"- Right source in the top three: {sum(bool(r.found) for r in routed)}/{len(routed)}",
    ]
    if ran:
        lines.append(f"- Live value returned: {sum(r.live == 'passed' for r in ran)}/{len(ran)}")
    lines += ["", "| Industry | Full | Partial | Gap | Found | Live |", "| --- |" + " ---: |" * 5]
    for name in dict.fromkeys(r.industry for r in rows):
        part = [r for r in rows if r.industry == name]
        kinds = Counter(r.answer for r in part)
        seen = [r for r in part if r.found is not None]
        tried = [r for r in part if r.live != "not_run"]
        lines.append(
            f"| {name} | {kinds['full']} | {kinds['partial']} | {kinds['gap']} | "
            f"{sum(bool(r.found) for r in seen)}/{len(seen)} | "
            f"{sum(r.live == 'passed' for r in tried)}/{len(tried)} |"
        )
    problems = [r for r in rows if r.live in ("empty", "failed")]
    if problems:
        lines += ["", "### Live problems"]
        lines += [f"- {r.id} {r.question} — {r.live}: {r.detail}" for r in problems]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Contact each publisher once")
    parser.add_argument("--only", help="One question ID or industry")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = asyncio.run(evaluate(args.live, args.only))
    if args.output:
        payload = [r.model_dump(exclude_none=True) for r in rows]
        args.output.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    print(summary(rows))
    if args.live:
        print("\n### Values to check by eye\n")
        print("\n".join(f"- {r.id} {r.question} {r.value}" for r in rows if r.value))


if __name__ == "__main__":
    main()
