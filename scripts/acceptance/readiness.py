"""Compare a question-only plan against the published operation labels, without remote calls."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from pergamon import __version__
from pergamon.app import create_app
from pergamon.planning import PlanRequest, prepare

ROOT = Path(__file__).resolve().parents[2]


async def run(output: Path, baseline: bool) -> bool:
    if baseline and __version__ != "0.3.0":
        raise RuntimeError("Run the baseline in the 0.3 environment")
    app = create_app()
    rows = []
    try:
        for group in ("field", "blind"):
            for example in json.loads((ROOT / f"scripts/discovery_{group}.json").read_text()):
                expected = set(example["expected"])
                if expected == {"none"}:
                    continue
                req = PlanRequest(task=example["query"], candidates=3)
                if baseline:
                    plan = prepare(app.state.registry, req)
                else:
                    from pergamon.intent import plan_question

                    plan = plan_question(app.state.registry, req)
                hits = [f"{c.provider}/{c.capability}" for c in plan.candidates[:3]]
                calls = [f"{c.provider}/{c.capability}" for c in plan.calls]
                rows.append(
                    {
                        "question": req.task,
                        "candidates": hits,
                        "calls": calls,
                        "hit": bool(expected.intersection(hits)),
                        "ready": bool(expected.intersection(calls)),
                        "wrong_only": bool(calls and not expected.intersection(calls)),
                        "other_ready": sorted(set(calls) - expected),
                    }
                )
    finally:
        await app.state.http.close()
        await app.state.cache.close()
    counts = {
        name: sum(bool(r[name]) for r in rows)
        for name in ("hit", "ready", "wrong_only", "other_ready")
    }
    totals = {"version": __version__, "baseline": baseline, "questions": len(rows), **counts}
    print(json.dumps(totals))
    await asyncio.to_thread(
        output.write_text,
        json.dumps({**totals, "results": rows}, indent=2, ensure_ascii=False) + "\n",
    )
    return len(rows) == 206 and (baseline or counts["ready"] >= 36 and counts["wrong_only"] <= 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.output, args.baseline)) else 1)
