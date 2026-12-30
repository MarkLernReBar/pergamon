"""Re-run the labeled questions against an actual server and compare to the saved baseline."""

import argparse
import json
from pathlib import Path

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("base_url", help="URL of the running Pergamon instance")
    args = parser.parse_args()
    results = []
    with httpx.Client(base_url=args.base_url, timeout=10) as client:
        baseline = json.loads(Path("docs/discovery-baseline.json").read_text())
        expansion = json.loads(Path("scripts/discovery_expansion.json").read_text())
        for row in baseline:
            if row["query"] in expansion:
                assert row["expected"] == ["none"] and row["rank"] is None
                row["expected"] = expansion.pop(row["query"])
        for query, expected in expansion.items():
            baseline.append({"query": query, "expected": expected, "rank": None, "added": True})
        for row in baseline:
            response = client.get("/v1/capabilities/search", params={"q": row["query"], "limit": 3})
            response.raise_for_status()
            hits = [f"{r['provider']}/{r['capability']}" for r in response.json() if r["provider"]]
            rank = next((i for i, key in enumerate(hits, 1) if key in row["expected"]), None)
            results.append(
                {
                    "query": row["query"],
                    "expected": row["expected"],
                    "baseline": row["rank"],
                    "baseline_tested": not row.get("added", False),
                    "results": hits,
                    "rank": rank,
                }
            )
    positive = [row for row in results if row["expected"] != ["none"]]
    negative = [row for row in results if row["expected"] == ["none"]]
    metrics = {
        "baseline_file": "docs/discovery-baseline.json",
        "supported": len(positive),
        "baseline_supported": sum(
            row["expected"] != ["none"]
            for row in json.loads(Path("docs/discovery-baseline.json").read_text())
        ),
        "unsupported": len(negative),
        "baseline_top3": sum(bool(row["baseline"]) for row in positive),
        "top1": sum(row["rank"] == 1 for row in positive),
        "top3": sum(bool(row["rank"]) for row in positive),
        "abstained": sum(not row["results"] for row in negative),
    }
    print(json.dumps(metrics))
    Path("docs/discovery-evaluation.json").write_text(
        json.dumps({**metrics, "questions": results}, indent=2) + "\n"
    )
    assert metrics["top3"] == len(positive) and metrics["abstained"] == len(negative)


if __name__ == "__main__":
    main()
