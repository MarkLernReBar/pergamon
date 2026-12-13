"""Evaluate legal-operator decisions on a balanced set of independently labelled pairs.

``--corrections`` adds a second, explicitly separate score. The corrections file may change
only the value of one identifier on one side of one pair, so no label, name, address or other
field can be edited. The original fixture is always scored first and unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Literal, TypedDict

from checks import Pair, load_suite
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, field_validator

# The corrections were written against this exact frozen fixture (open-set identities.json).
FROZEN_FIXTURE_SHA256 = "596f6d48626f05c4b9d0e78f319b51b443b86685d5d6540f489f0c11b44976be"


class Correction(BaseModel, extra="forbid"):
    """One identifier value replaced on one side of one pair."""

    id: str = Field(min_length=1)
    side: Literal["left", "right"]
    key: str = Field(min_length=1)
    before: str = Field(min_length=1)
    after: str = Field(min_length=1)
    reason: str = Field(min_length=1)

    @field_validator("before", "after")
    @classmethod
    def _bare_value(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("identifier value has surrounding whitespace")
        return value


class CorrectionError(ValueError):
    """The corrections do not apply cleanly to the fixture."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_sha256(pairs: list[Pair]) -> str:
    """Digest of the pairs in a fixed serialization, so two fixtures compare by content."""
    body = [p.model_dump(mode="json") for p in pairs]
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256_bytes(text.encode())


def identifiers_of(side: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    found = side.get("identifiers")
    return found if isinstance(found, dict) else None


def load_corrections(path: Path) -> list[Correction]:
    return TypeAdapter(list[Correction]).validate_json(path.read_bytes())


def apply_corrections(pairs: list[Pair], corrections: list[Correction]) -> list[Pair]:
    """Return a corrected copy, refusing anything but an exact identifier-value replacement."""
    if not corrections:
        raise CorrectionError("corrections file is empty")
    corrected = [p.model_copy(deep=True) for p in pairs]
    by_id = {p.id: p for p in corrected}
    seen: set[tuple[str, str, str]] = set()
    for c in corrections:
        target = (c.id, c.side, c.key)
        if target in seen:
            raise CorrectionError(f"duplicate correction for {c.id} {c.side} {c.key}")
        seen.add(target)
        pair = by_id.get(c.id)
        if pair is None:
            raise CorrectionError(f"unknown pair {c.id}")
        if c.before == c.after:
            raise CorrectionError(f"no-op correction for {c.id} {c.side} {c.key}")
        identifiers = identifiers_of(getattr(pair, c.side))
        if identifiers is None or c.key not in identifiers:
            raise CorrectionError(f"{c.id} {c.side} has no identifier {c.key!r}")
        if identifiers[c.key] != c.before:
            raise CorrectionError(
                f"{c.id} {c.side} {c.key} is {identifiers[c.key]!r}, not the quoted {c.before!r}"
            )
        identifiers[c.key] = c.after
    for c in corrections:
        elsewhere = {
            q.id
            for q in corrected
            if q.id != c.id
            for side in (q.left, q.right)
            if (ids := identifiers_of(side)) is not None and ids.get(c.key) == c.after
        }
        if elsewhere:
            raise CorrectionError(
                f"{c.after} under {c.key} would also appear in {sorted(elsewhere)}"
            )
    return corrected


class Decision(TypedDict):
    id: str
    category: str
    status: Literal["match", "different", "unresolved"]
    reason: str


class Summary(TypedDict):
    passed: bool
    pairs: int
    counts: dict[str, int]
    precision: float
    recall: float
    abstained: int


class Scores(Summary):
    results: list[Decision]


class ChangedDecision(TypedDict):
    id: str
    before: Decision
    after: Decision


class CorrectedReport(TypedDict):
    scope: str
    original_fixture_sha256: str
    original_fixture_canonical_sha256: str
    corrections_sha256: str
    corrected_fixture_canonical_sha256: str
    corrections: list[dict[str, JsonValue]]
    original_replay: Summary
    corrected: Summary
    result_changes: list[ChangedDecision]
    results: list[Decision]


def summary(report: Scores) -> Summary:
    return Summary(
        passed=report["passed"],
        pairs=report["pairs"],
        counts=report["counts"],
        precision=report["precision"],
        recall=report["recall"],
        abstained=report["abstained"],
    )


def score(pairs: list[Pair]) -> Scores:
    from pergamon.resolution import EntityInput, compare

    results: list[Decision] = []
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
    return {
        "passed": passed,
        "pairs": len(pairs),
        "counts": dict(counts),
        "precision": precision,
        "recall": recall,
        "abstained": sum(r["status"] == "unresolved" for r in results),
        "results": results,
    }


def corrected_report(
    original: Scores,
    corrected: Scores,
    corrections: list[Correction],
    fixture_bytes: bytes,
    corrections_bytes: bytes,
    original_pairs: list[Pair],
    corrected_pairs: list[Pair],
) -> CorrectedReport:
    first = {r["id"]: r for r in original["results"]}
    changes: list[ChangedDecision] = [
        {"id": r["id"], "before": first[r["id"]], "after": r}
        for r in corrected["results"]
        if r != first[r["id"]]
    ]
    return {
        "scope": (
            "Post-hoc identifier errata scored with the current matcher. Not an independent "
            "result: the faults were found after the first score, and the original fixture "
            "replay is reported separately."
        ),
        "original_fixture_sha256": sha256_bytes(fixture_bytes),
        "original_fixture_canonical_sha256": canonical_sha256(original_pairs),
        "corrections_sha256": sha256_bytes(corrections_bytes),
        "corrected_fixture_canonical_sha256": canonical_sha256(corrected_pairs),
        "corrections": [c.model_dump() for c in corrections],
        "original_replay": summary(original),
        "corrected": summary(corrected),
        "result_changes": changes,
        "results": corrected["results"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=Path(__file__).with_name("cases"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--corrections",
        type=Path,
        help="identifier-only errata for the frozen open fixture; scored separately",
    )
    parser.add_argument(
        "--corrected-output",
        type=Path,
        help="where the separate corrected score goes (required with --corrections)",
    )
    args = parser.parse_args(argv)
    if (args.corrections is None) != (args.corrected_output is None):
        parser.error("--corrections and --corrected-output go together")
    if args.corrected_output is not None and args.corrected_output == args.output:
        parser.error("--corrected-output must differ from --output")
    _, _, pairs = load_suite(args.suite)
    original = score(pairs)
    args.output.write_text(json.dumps(original, indent=2) + "\n")
    print(json.dumps(summary(original)))
    if args.corrections is not None:
        fixture_bytes = (args.suite / "identities.json").read_bytes()
        if sha256_bytes(fixture_bytes) != FROZEN_FIXTURE_SHA256:
            raise SystemExit("corrections apply only to the frozen open identities.json")
        corrections_bytes = args.corrections.read_bytes()
        corrections = load_corrections(args.corrections)
        try:
            corrected_pairs = apply_corrections(pairs, corrections)
        except CorrectionError as error:
            raise SystemExit(f"refusing corrections: {error}") from error
        corrected = score(corrected_pairs)
        report = corrected_report(
            original,
            corrected,
            corrections,
            fixture_bytes,
            corrections_bytes,
            pairs,
            corrected_pairs,
        )
        args.corrected_output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"corrected": summary(corrected)}))
    return 0 if original["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
