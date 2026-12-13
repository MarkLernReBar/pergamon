"""Identifier errata for the frozen open entity panel are scored apart from the first result."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from pydantic import JsonValue, ValidationError

if TYPE_CHECKING:
    from checks import Pair
    from identities import Correction

ROOT = Path(__file__).parents[1]
OPEN = ROOT / "scripts/acceptance/open"
BENCH = ROOT / "docs/benchmarks/0.6"
FIXTURE_SHA = "596f6d48626f05c4b9d0e78f319b51b443b86685d5d6540f489f0c11b44976be"
CORRECTIONS_SHA = "a42b5382e8e1fbdead159787c820b7f60e48fbe56d8ed5ba556bd7d81bb1a815"
FIRST_SHA = "bc0c0d8c56d297063b0d9f9da572940c658a084589cc988e84f9a94781764645"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def ids(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts/acceptance"))
    return importlib.import_module("identities")


@pytest.fixture
def pairs(ids: ModuleType) -> list[Pair]:
    from checks import load_suite

    return load_suite(OPEN)[2]


def correction(**changes: JsonValue) -> dict[str, JsonValue]:
    base = {
        "id": "open-pair-093",
        "side": "left",
        "key": "usdot",
        "before": "1873340",
        "after": "1640822",
        "reason": "carried over from an unrelated pair",
    }
    return {**base, **changes}


def parse(ids: ModuleType, *items: dict[str, JsonValue]) -> list[Correction]:
    return [ids.Correction.model_validate(i) for i in items]


def test_inputs_are_the_frozen_files() -> None:
    assert sha(OPEN / "identities.json") == FIXTURE_SHA
    assert sha(OPEN / "identifier-corrections.json") == CORRECTIONS_SHA
    assert sha(BENCH / "identity-first.json") == FIRST_SHA


def test_the_authorized_corrections_replace_only_identifier_values(
    ids: ModuleType, pairs: list[Pair]
) -> None:
    corrections = ids.load_corrections(OPEN / "identifier-corrections.json")
    before = [p.model_dump() for p in pairs]
    corrected = ids.apply_corrections(pairs, corrections)
    assert [p.model_dump() for p in pairs] == before, "the original panel must not be mutated"
    touched = {(c.id, c.side, c.key) for c in corrections}
    assert len(touched) == len(corrections) == 4
    for old, new in zip(pairs, corrected, strict=True):
        assert (old.id, old.same, old.reason) == (new.id, new.same, new.reason)
        for side in ("left", "right"):
            old_side, new_side = getattr(old, side), getattr(new, side)
            assert {k: v for k, v in old_side.items() if k != "identifiers"} == {
                k: v for k, v in new_side.items() if k != "identifiers"
            }
            for key in old_side["identifiers"]:
                if (old.id, side, key) in touched:
                    assert new_side["identifiers"][key] != old_side["identifiers"][key]
                else:
                    assert new_side["identifiers"][key] == old_side["identifiers"][key]
    assert ids.canonical_sha256(pairs) != ids.canonical_sha256(corrected)


@pytest.mark.parametrize(
    "bad",
    [
        {"side": "middle"},
        {"before": ""},
        {"after": ""},
        {"reason": ""},
        {"after": " 1640822"},
        {"same": True},
        {"name": "Other Freight, Inc."},
    ],
)
def test_the_file_schema_refuses_label_and_free_field_edits(
    ids: ModuleType, bad: dict[str, JsonValue]
) -> None:
    with pytest.raises(ValidationError):
        ids.Correction.model_validate(correction(**bad))


def test_the_file_schema_requires_every_quoted_field(ids: ModuleType) -> None:
    for field in ("id", "side", "key", "before", "after", "reason"):
        item = correction()
        del item[field]
        with pytest.raises(ValidationError):
            ids.Correction.model_validate(item)


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ([], "empty"),
        ([correction(), correction(after="1640823")], "duplicate"),
        ([correction(after="1873340")], "no-op"),
        ([correction(before="1873341")], "not the quoted"),
        ([correction(id="open-pair-999")], "unknown pair"),
        ([correction(key="ein")], "no identifier"),
        ([correction(side="right", before="2209154", key="orgnr")], "no identifier"),
    ],
)
def test_corrections_that_do_not_apply_cleanly_are_refused(
    ids: ModuleType, pairs: list[Pair], items: list[dict[str, JsonValue]], message: str
) -> None:
    with pytest.raises(ids.CorrectionError, match=message):
        ids.apply_corrections(pairs, parse(ids, *items))


def test_a_value_already_used_by_another_pair_is_refused(
    ids: ModuleType, pairs: list[Pair]
) -> None:
    other = next(p for p in pairs if p.id == "open-pair-099").left["identifiers"]["usdot"]
    assert other == "1873340"
    with pytest.raises(ids.CorrectionError, match="would also appear"):
        ids.apply_corrections(
            pairs,
            parse(
                ids,
                correction(
                    id="open-pair-094",
                    side="left",
                    key="orgnr",
                    before="991652884",
                    after="952038818",
                ),
            ),
        )


def run(ids: ModuleType, tmp_path: Path, suite: Path, corrections: Path) -> tuple[int, Path, Path]:
    replay, corrected = tmp_path / "replay.json", tmp_path / "corrected.json"
    code = ids.main(
        [
            "--suite", str(suite),
            "--output", str(replay),
            "--corrections", str(corrections),
            "--corrected-output", str(corrected),
        ]
    )  # fmt: skip
    return code, replay, corrected


def test_a_changed_fixture_is_refused(ids: ModuleType, tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    shutil.copytree(OPEN, suite)
    data = json.loads((suite / "identities.json").read_text())
    data[0]["left"]["name"] += " Ltd"
    (suite / "identities.json").write_text(json.dumps(data, indent=2) + "\n")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SystemExit, match="frozen open identities.json"):
        run(ids, out, suite, suite / "identifier-corrections.json")


def test_a_bad_file_stops_before_any_corrected_score_is_written(
    ids: ModuleType, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([correction(before="1873341")]))
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(SystemExit, match="refusing corrections"):
        run(ids, out, OPEN, bad)
    assert not (out / "corrected.json").exists()


def test_options_must_be_given_together_and_not_collide(ids: ModuleType, tmp_path: Path) -> None:
    for argv in (
        ["--output", str(tmp_path / "a.json"), "--corrections", str(OPEN / "x.json")],
        ["--output", str(tmp_path / "a.json"), "--corrected-output", str(tmp_path / "b.json")],
        [
            "--output", str(tmp_path / "a.json"),
            "--corrections", str(OPEN / "identifier-corrections.json"),
            "--corrected-output", str(tmp_path / "a.json"),
        ],
    ):  # fmt: skip
        with pytest.raises(SystemExit) as raised:
            ids.main(["--suite", str(OPEN), *argv])
        assert raised.value.code == 2


def test_without_corrections_the_output_has_the_original_shape(
    ids: ModuleType, tmp_path: Path
) -> None:
    out = tmp_path / "plain.json"
    ids.main(["--suite", str(OPEN), "--output", str(out)])
    assert out.read_bytes() == (BENCH / "identity-replay.json").read_bytes()
    first = json.loads((BENCH / "identity-first.json").read_text())
    assert list(json.loads(out.read_text())) == list(first)


def test_committed_reports_regenerate_from_the_current_matcher(
    ids: ModuleType, tmp_path: Path
) -> None:
    code, replay, corrected = run(ids, tmp_path, OPEN, OPEN / "identifier-corrections.json")
    assert replay.read_bytes() == (BENCH / "identity-replay.json").read_bytes()
    assert corrected.read_bytes() == (BENCH / "identity-corrected.json").read_bytes()
    assert code == (0 if json.loads(replay.read_text())["passed"] else 1)


def test_reports_are_attributed_and_kept_apart(ids: ModuleType, pairs: list[Pair]) -> None:
    first = json.loads((BENCH / "identity-first.json").read_text())
    replay = json.loads((BENCH / "identity-replay.json").read_text())
    report = json.loads((BENCH / "identity-corrected.json").read_text())
    corrections = ids.load_corrections(OPEN / "identifier-corrections.json")
    corrected_pairs = ids.apply_corrections(pairs, corrections)

    assert report["original_fixture_sha256"] == FIXTURE_SHA
    assert report["corrections_sha256"] == CORRECTIONS_SHA
    assert report["original_fixture_canonical_sha256"] == ids.canonical_sha256(pairs)
    assert report["corrected_fixture_canonical_sha256"] == ids.canonical_sha256(corrected_pairs)
    assert report["corrections"] == [c.model_dump() for c in corrections]
    assert "Not an independent result" in report["scope"]

    assert [r["id"] for r in first["results"]] == [r["id"] for r in replay["results"]]
    assert [r["id"] for r in report["results"]] == [r["id"] for r in replay["results"]]
    assert first["pairs"] == replay["pairs"] == report["corrected"]["pairs"] == 100
    assert report["original_replay"] == {k: v for k, v in replay.items() if k != "results"}

    labels = {p.id: p.same for p in pairs}
    for name, results in (("replay", replay["results"]), ("corrected", report["results"])):
        counts: dict[str, int] = {}
        for r in results:
            counts[r["category"]] = counts.get(r["category"], 0) + 1
            positive = r["category"] in ("true_positive", "false_negative")
            assert positive == labels[r["id"]], name
        summary = replay if name == "replay" else report["corrected"]
        assert counts == summary["counts"], name
        assert summary["abstained"] == sum(r["status"] == "unresolved" for r in results), name

    corrected_ids = {c.id for c in corrections}
    assert {c["id"] for c in report["result_changes"]} <= corrected_ids
    assert report["result_changes"], "the errata must change at least one decision to matter"
    unchanged = {r["id"]: r for r in replay["results"]} | {
        c["id"]: c["after"] for c in report["result_changes"]
    }
    assert [unchanged[r["id"]] for r in report["results"]] == report["results"]
    # The first published run predates the identifier support now in the matcher, so it is kept
    # as published rather than reconciled with the replay.
    assert first["counts"] != replay["counts"]
