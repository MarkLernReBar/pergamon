"""Measure ranked discovery and abstention on labeled field questions over HTTP."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx
from pydantic import BaseModel, Field, TypeAdapter

HERE = Path(__file__).resolve().parent


class Question(BaseModel, extra="forbid"):
    query: str = Field(min_length=1)
    expected: list[str] = Field(min_length=1)


class Judgement(Question):
    results: list[str]
    rank: int | None
    correct: bool


def evaluate(client: httpx.Client, path: Path) -> list[Judgement]:
    questions = TypeAdapter(list[Question]).validate_json(path.read_bytes())
    if not questions or len(set(q.query for q in questions)) != len(questions):
        raise ValueError(f"Empty suite or duplicate prompts in {path}")
    inventory = client.get("/v1/providers").raise_for_status().json()["providers"]
    registered = {f"{p['id']}/{op}" for p in inventory for op in p["capabilities"]}
    results = []
    for q in questions:
        unsupported = q.expected == ["none"]
        if not unsupported and not set(q.expected) <= registered:
            raise ValueError(f"Unregistered expectation for {q.query}")
        res = client.get("/v1/capabilities/search", params={"q": q.query, "limit": 3})
        rows = res.raise_for_status().json()
        # A row without a provider says that no source holds the fact.
        hits = [f"{r['provider']}/{r['capability']}" for r in rows if r["provider"]]
        rank = next((i for i, hit in enumerate(hits, 1) if hit in q.expected), None)
        results.append(
            Judgement(
                **q.model_dump(),
                results=hits,
                rank=rank,
                correct=not hits if unsupported else rank is not None,
            )
        )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    suites = {}
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        for name in ("field", "blind", "specialist"):
            rows = evaluate(client, HERE / f"discovery_{name}.json")
            supported = [r for r in rows if r.expected != ["none"]]
            unsupported = [r for r in rows if r.expected == ["none"]]
            summary = {
                "supported": len(supported),
                "top1": sum(r.rank == 1 for r in supported),
                "top3": sum(r.correct for r in supported),
                "unsupported": len(unsupported),
                "abstained": sum(r.correct for r in unsupported),
            }
            print(name, summary)
            suites[name] = {**summary, "questions": [r.model_dump() for r in rows]}
    args.output.write_text(json.dumps(suites, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
