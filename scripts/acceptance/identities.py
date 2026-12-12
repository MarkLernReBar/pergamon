"""Evaluate legal-operator decisions on a balanced set of independently labelled pairs."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from checks import load_suite


def main() -> int:
    from pergamon.resolution import EntityInput, compare

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=Path(__file__).with_name("cases"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    _, _, pairs = load_suite(args.suite)
    results = []
    for pair in pairs:
        outcome = compare(
            EntityInput.model_validate(pair.left), EntityInput.model_validate(pair.right)
        )
        assert outcome.status in ("match", "different", "unresolved")
        assert outcome.reason
        if outcome.status == "match":
            category = "true_positive" if pair.same else "false_positive"
        else:
            category = "false_negative" if pair.same else "true_negative"
        results.append(
            {
                "id": pair.id,
                "category": category,
                "status": outcome.status,
                "reason": outcome.reason,
            }
        )
    counts = Counter(r["category"] for r in results)
    matched = counts["true_positive"]
    positive = matched + counts["false_positive"]
    precision = matched / positive if positive else 0.0
    recall = matched / (matched + counts["false_negative"])
    passed = precision >= 0.98 and counts["false_positive"] == 0
    summary = {
        "passed": passed,
        "pairs": len(pairs),
        "counts": dict(counts),
        "precision": precision,
        "recall": recall,
        "abstained": sum(r["status"] == "unresolved" for r in results),
    }
    args.output.write_text(json.dumps({**summary, "results": results}, indent=2) + "\n")
    print(json.dumps(summary))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
