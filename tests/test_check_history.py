"""The quality history: validated reports in, an anonymous comparison out. No network."""

from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance"))
from history import Comparison, compare, failure_kind, main  # noqa: E402

SNAPSHOT = json.loads((ROOT / "docs/assets/checks.json").read_text())


def write(tmp_path: Path, name: str, day: int = 0, **failures: dict) -> Path:
    """A real report with its run time moved by `day` days and some rows marked failed."""
    raw = copy.deepcopy(SNAPSHOT)
    start = datetime.fromisoformat(raw["checked_at"]) + timedelta(days=day)
    raw["checked_at"] = start.isoformat()
    for row in raw["checks"]:
        change = failures.get(f"{row['provider']}__{row['capability'].replace('.', '_')}")
        if change:
            row.update(passed=False, records=0, hosts=[], body_sha256=None, **change)
    path = tmp_path / name
    path.write_text(json.dumps(raw))
    return path


def operation(result: Comparison, provider: str, capability: str):
    return next(
        o for o in result.operations if (o.provider, o.capability) == (provider, capability)
    )


def test_repo_snapshot_alone_is_valid_but_not_ranked_by_default():
    result = compare([ROOT / "docs/assets/checks.json"], min_samples=3)
    assert len(result.reports) == 1 and len(result.operations) == 12
    assert all(o.rank is None and o.samples == 1 for o in result.operations)
    assert all("1 of 3" in (o.unranked_reason or "") for o in result.operations)
    assert all(o.valid == 1 and o.failed == 0 for o in result.operations)


def test_timing_comes_from_the_report_and_stays_separate_per_stage(tmp_path):
    paths = [write(tmp_path, f"{n}.json", day=n) for n in range(3)]
    result = compare(paths, min_samples=3)
    by_name = {(r["provider"], r["capability"]): r for r in SNAPSHOT["checks"]}
    for o in result.operations:
        row = by_name[(o.provider, o.capability)]
        assert o.fresh.median_ms == row["elapsed_ms"] and o.fresh.samples == 3
        assert o.cached.median_ms == row["cached_ms"] and o.cached.samples == 3
        assert o.hosts == row["hosts"]
        assert o.rank == 1 and o.samples == 3


def test_failed_rows_stay_visible_and_rank_below_working_operations(tmp_path):
    paths = [
        write(tmp_path, "a.json", 0, bluesky__profiles_get={"error": "HTTP 503"}),
        write(tmp_path, "b.json", 1, bluesky__profiles_get={"error": "ReadTimeout"}),
        write(tmp_path, "c.json", 2),
        write(tmp_path, "d.json", 3, crossref__works_updates={"error": "Wrong DID"}),
    ]
    result = compare(paths, min_samples=3)
    flaky = operation(result, "bluesky", "profiles.get")
    assert (flaky.samples, flaky.valid, flaky.failed, flaky.valid_rate) == (4, 2, 2, 0.5)
    assert [o.failure for o in flaky.observations] == ["http_status", "transport", None, None]
    assert flaky.fresh.samples == 2 and flaky.cached.samples == 2
    assert all(
        o.fresh_ms is None and o.cached_ms is None for o in flaky.observations if not o.passed
    )
    updates = operation(result, "crossref", "works.updates")
    assert [o.failure for o in updates.observations if not o.passed] == ["check_failed"]
    ranks = {(o.provider, o.capability): o.rank for o in result.operations}
    assert ranks[("crossref", "works.updates")] == 11  # ten operations are fully valid
    assert ranks[("bluesky", "profiles.get")] == 12
    assert [o.rank for o in result.operations] == sorted(o.rank for o in result.operations)


def test_all_failed_operation_is_kept_with_no_timing(tmp_path):
    paths = [
        write(tmp_path, f"{n}.json", n, itunes__apps_get={"error": "HTTP 500"}) for n in range(3)
    ]
    o = operation(compare(paths, min_samples=3), "itunes", "apps.get")
    assert (o.valid, o.failed, o.valid_rate, o.hosts) == (0, 3, 0.0, [])
    assert o.fresh.median_ms is None and o.cached.samples == 0 and o.rank == 12


def test_duplicate_copies_do_not_inflate_the_sample(tmp_path):
    first = write(tmp_path, "first.json", 0)
    copy_of_first = tmp_path / "copy.json"
    copy_of_first.write_text(first.read_text())
    reformatted = tmp_path / "pretty.json"
    reformatted.write_text(json.dumps(json.loads(first.read_text()), indent=4))
    result = compare([first, copy_of_first, reformatted, write(tmp_path, "next.json", 1)], 1)
    assert len(result.reports) == 2 and result.duplicates_ignored == 2
    assert all(o.samples == 2 for o in result.operations)


def test_two_different_reports_claiming_the_same_run_are_rejected(tmp_path):
    first = write(tmp_path, "a.json", 0)
    other = write(tmp_path, "b.json", 0, itunes__apps_get={"error": "HTTP 500"})
    with pytest.raises(ValueError, match="same run"):
        compare([first, other], 1)


def test_reports_are_validated_by_the_monitor_not_trusted(tmp_path):
    raw = copy.deepcopy(SNAPSHOT)
    raw["checks"][0]["records"] = 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="not a valid report"):
        compare([bad], 1)
    raw = copy.deepcopy(SNAPSHOT)
    del raw["checks"][-1]
    short = tmp_path / "short.json"
    short.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="Incomplete"):
        compare([short], 1)
    raw = copy.deepcopy(SNAPSHOT)
    raw["checked_at"] = "2026-12-13T16:22:40"
    naive = tmp_path / "naive.json"
    naive.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="time zone"):
        compare([naive], 1)


def test_published_file_has_no_raw_errors_options_paths_or_unsafe_hosts(tmp_path):
    secret = "alice@example.com wrote /Users/alice/token"
    raw = copy.deepcopy(SNAPSHOT)
    raw["checks"][0].update(passed=False, records=0, hosts=[], body_sha256=None, error=secret)
    path = tmp_path / "personal-name-run-42.json"
    path.write_text(json.dumps(raw))
    out = tmp_path / "out.json"
    assert main_with([str(path), "--min-samples", "1", "--output", str(out)]) == 0
    text = out.read_text()
    assert secret not in text and "alice" not in text and "personal-name" not in text
    assert str(tmp_path) not in text and "/Users" not in text
    keys: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            keys.update(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(text))
    assert not keys & {"error", "options", "body_sha256", "fetched_at", "path", "name"}
    raw = copy.deepcopy(SNAPSHOT)
    raw["checks"][1]["hosts"] = ["evil host/\n"]
    unsafe = tmp_path / "unsafe.json"
    unsafe.write_text(json.dumps(raw))
    with pytest.raises(ValidationError):
        compare([unsafe], 1)


def test_cli_is_deterministic_and_output_round_trips(tmp_path):
    paths = [str(write(tmp_path, f"{n}.json", n)) for n in range(3)]
    first, second = tmp_path / "out-a.json", tmp_path / "out-b.json"
    assert main_with([*paths, "--output", str(first)]) == 0
    assert main_with([*reversed(paths), "--output", str(second)]) == 0
    assert first.read_bytes() == second.read_bytes()
    result = Comparison.model_validate_json(first.read_bytes())
    assert [r.checked_at for r in result.reports] == sorted(r.checked_at for r in result.reports)
    assert result.first_checked_at == result.reports[0].checked_at
    assert all(len(o.observations) == o.samples == len(result.reports) for o in result.operations)
    pinned = {r.sha256 for r in result.reports}
    assert all(obs.report in pinned for o in result.operations for obs in o.observations)


def test_cli_reports_bad_input_without_writing(tmp_path, capsys):
    out = tmp_path / "out.json"
    assert main_with([str(tmp_path / "missing.json"), "--output", str(out)]) == 2
    assert not out.exists() and "error:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ("HTTP 503", "http_status"),
        ("ReadTimeout", "transport"),
        ("ConnectError", "transport"),
        ("KeyError", "unexpected_shape"),
        ("Wrong DID", "check_failed"),
        (None, "unknown"),
    ],
)
def test_failure_kind_never_returns_the_raw_message(error, kind):
    assert failure_kind(error) == kind


def main_with(argv: list[str]) -> int:
    old = sys.argv
    sys.argv = ["history.py", *argv]
    try:
        return main()
    finally:
        sys.argv = old
