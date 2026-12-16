"""Check the release evidence offline without discarding incomplete attempts."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from pergamon.providers.public_filings import DATASET_URL, README_URL
from pergamon.research import RecordCall
from pergamon.workflows import list_workflows

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SUITES = SCRIPTS / "acceptance"
DATA = ROOT / "docs/benchmarks/0.6"
ASSETS = ROOT / "docs/assets"


@pytest.fixture(autouse=True)
def scripts_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.syspath_prepend(str(SUITES))


def test_published_gallery_runs_match_the_downloadable_recipes():
    from recipes import Results, gallery_items

    report = Results.model_validate_json((DATA.parent / "0.8/gallery.json").read_bytes())
    items = {item.id: item for item in gallery_items()}
    assert report.version == "0.8.0"
    assert len(report.runs) == len({r.workflow for r in report.runs}) == 7
    migration = Results.model_validate_json((DATA.parent / "crm-migration.json").read_bytes())
    assert [item.workflow for item in migration.runs] == ["crm-migration"]
    assert {run.workflow for run in report.runs + migration.runs} == items.keys()
    for run in report.runs + migration.runs:
        assert run.recipe_sha256 == items[run.workflow].example.query_hash()
        assert run.rows == run.csv_rows == run.refreshed_rows == run.changes.unchanged > 0
        assert run.source_calls > 0 and run.publisher_requests >= run.source_calls
        assert run.preview_requests == run.export_requests == run.snapshot_sources == 0
        assert not any(
            (run.changes.changed, run.changes.removed, run.changes.added, run.changes.unobserved)
        )


def test_gallery_selects_one_recipe_and_rejects_duplicate_ids_or_execution_flags(tmp_path):
    from recipes import gallery_items

    assert [item.id for item in gallery_items(only="hospital-beds")] == ["hospital-beds"]
    with pytest.raises(ValueError, match="Unknown gallery recipe"):
        gallery_items(only="unknown")
    entry = json.loads((ASSETS / "recipes.json").read_bytes())[0]
    path = tmp_path / "recipes.json"
    path.write_text(json.dumps([entry, entry]))
    with pytest.raises(ValueError, match="unique"):
        gallery_items(path)
    entry["recipe"]["fresh"] = False
    path.write_text(json.dumps([entry]))
    with pytest.raises(ValidationError, match="only set workflow"):
        gallery_items(path)


def test_public_examples_have_checked_rows_citations_and_refreshes():
    from recipes import FIELDS, Excerpt, Results

    report = Results.model_validate_json((DATA / "workflows.json").read_bytes())
    erate = Results.model_validate_json((DATA.parent / "erate.json").read_bytes())
    report.runs.extend(erate.runs)
    entries = list_workflows()
    assert erate.runs[0].recipe_sha256 == entries[-2].example.query_hash()
    prospect = Results.model_validate_json((DATA.parent / "prospect.json").read_bytes())
    assert prospect.runs[0].recipe_sha256 == entries[-1].example.query_hash()
    report.runs.extend(prospect.runs)
    examples = TypeAdapter(dict[str, Excerpt]).validate_json(
        (ASSETS / "workflow-results.json").read_bytes()
    )
    assert json.loads((ASSETS / "workflows.json").read_bytes()) == [
        e.model_dump(mode="json", exclude_none=True) for e in entries
    ]
    assert [run.workflow for run in report.runs] == [e.id for e in entries]
    assert examples.keys() == FIELDS.keys() == {entry.id for entry in entries}
    updated = Results.model_validate_json((DATA.parent / "0.10/workflows.json").read_bytes())
    latest = {r.workflow: r for r in updated.runs}
    assert set(latest) == {"growth-signals", "counterparty-risk", "property-risk", "erate"}
    for original, entry in zip(report.runs, entries, strict=True):
        run = latest.get(entry.id, original)
        example = examples[run.workflow]
        if entry.id in latest:
            assert run.recipe_sha256 == entry.example.query_hash()
        if entry.id == "prospect":
            assert example.status == "partial"
            [site] = example.rows
            assert site.links["yellowpages"].status == "match"
            assert site.fields["allbiz.url"].source != site.fields["yellowpages.url"].source
            assert not any("contact." in k or "email" in k for k in site.fields)
        elif entry.id == "growth-signals":
            assert example.status == "partial"
            assert all(r.gaps or r.links for r in example.rows)
            links = [link for r in example.rows for link in r.links.values()]
            assert links and all(link.status == "unresolved" for link in links)
        elif entry.id == "property-risk":
            assert example.status == "partial"
            storms = [r for r in example.rows if "point" in r.links]
            assert storms and all(r.links["point"].status == "match" for r in storms)
            assert all(r.fields["STATE"].value == "FLORIDA" and r.gaps["scope"] for r in storms)
        elif entry.id == "counterparty-risk":
            assert example.status == "partial" and example.rows[0].gaps["screening"]
            assert example.sources[1].call.options["query"] == "Schneider National Carriers"
        else:
            assert example.status == "complete"
        if entry.id == "erate":
            assert any("rfp_documents" in r.fields for r in example.rows)
            assert any("total_pre_discount_costs" in r.fields for r in example.rows)
        assert run.preview_requests == run.export_requests == 0
        assert run.rows == run.csv_rows == len(example.rows) > 0
        assert len({row.key for row in example.rows}) == run.rows
        assert run.source_calls == len(example.sources)
        assert run.refreshed_rows > 0
        assert all(re.fullmatch("[a-f0-9]{64}", h) for h in (run.csv_sha256, run.response_sha256))
        changes = run.changes
        shared = changes.unchanged + len(changes.changed)
        assert shared + len(changes.removed) + len(changes.unobserved) == run.rows
        assert shared + len(changes.added) == run.refreshed_rows
        if run.workflow == "financials":
            assert run.publisher_requests == 0 and run.snapshot_sources == run.source_calls
        else:
            assert run.publisher_requests > 0 and run.snapshot_sources == 0
        for row in example.rows:
            assert row.fields.keys() <= set(FIELDS[run.workflow])
            for cell in row.fields.values():
                assert cell.record_id and cell.path
                source = example.sources[cell.source]
                p = source.provenance
                assert p.fetched_at.tzinfo and p.source_urls
                assert all(url.startswith("https://") for url in p.source_urls)
                if source.call.provider == "edgar-snapshot":
                    urls = [url for url in p.source_urls if url != README_URL]
                    pattern = re.escape(DATASET_URL) + "/(tree|blob)/[a-f0-9]{40}/sec/"
                    assert urls and all(re.match(pattern, url) for url in urls)


def test_public_examples_count_distinct_applicants_and_keep_citations():
    data = json.loads((ASSETS / "fieldwork.json").read_text())
    applications = data["requests"]
    funding = data["funding"]
    applicants = {row["ben"] for row in applications}
    assert len(applicants) == len({row["application"] for row in applications}) == 30
    assert len(funding) == len({line["frn"] for line in funding}) == 56
    prior = {line["ben"] for line in funding}
    assert prior <= applicants and len(prior) == 28
    assert len({line["ben"] for line in funding if line["expiration"] == "2027-06-30"}) == 23
    for row in applications:
        assert "2026-12-08" <= row["certified"] <= "2026-12-14"
        assert row["url"].startswith("https://publicdata.usac.org/")
        assert row["application"] in row["url"] and row["url"].endswith(".pdf")
    assert data["listings"] == 28 and len(data["jobs"]) == 6
    [migration] = [job for job in data["jobs"] if job["migration"]]
    assert migration["role"] == "Global CS Operations Manager"
    assert all(
        job["url"].startswith("https://jobs.ashbyhq.com/docplanner/") for job in data["jobs"]
    )


def test_new_specialist_checks_and_comparison_reproduce():
    from additions import WORKFLOWS, Check
    from history import compare

    operations = TypeAdapter(list[Check]).validate_json((DATA / "operations.json").read_bytes())
    assert len(operations) == len(WORKFLOWS)
    assert {(op.provider, op.capability) for op in operations} == WORKFLOWS
    for op in operations:
        assert op.passed and not op.error and op.hosts and op.body_sha256 and op.records
        assert op.fetched_at and op.elapsed_ms is not None and op.cached_ms is not None
    paths = [*sorted(DATA.parent.glob("*/checks/*.json")), ASSETS / "checks.json"]
    assert len(paths) >= 5
    assert compare(paths, 3).model_dump(mode="json") == json.loads(
        (ASSETS / "check-history.json").read_bytes()
    )


class Target(BaseModel, extra="forbid"):
    id: str
    call: RecordCall
    record_id: str
    host: str
    fetched_at: datetime


def test_independent_subject_sets_cover_different_records():
    from checks import load_suite

    seen: set[str] = set()
    for panel in ("open", "unseen", "holdout", "transfer"):
        suite = SUITES / panel
        prompts, _, _ = load_suite(suite)
        targets = TypeAdapter(list[Target]).validate_json((suite / "proof.json").read_bytes())
        by_id = {target.id: target for target in targets}
        assert len(targets) == len(by_id) == len(prompts)
        for question in prompts:
            target = by_id[question.id]
            assert target.record_id and target.record_id not in seen
            seen.add(target.record_id)
            assert target.host in {expected.host for expected in question.expect}
            assert target.fetched_at.tzinfo


@pytest.mark.parametrize(
    ("panel", "run"),
    [
        ("open", "subjects-first"),
        ("open", "subjects-replay"),
        ("open", "subjects-final"),
        ("unseen", "unseen-first"),
        ("unseen", "unseen-replay"),
        ("holdout", "holdout-first"),
        ("holdout", "holdout-replay"),
        ("holdout", "holdout-final"),
        ("transfer", "transfer-first"),
        ("transfer", "transfer-replay"),
    ],
)
def test_all_attempts_reconcile_with_the_frozen_subjects_and_controls(panel, run, tmp_path):
    from checks import load_suite
    from questions import Receipt, report

    suite = SUITES / panel
    cases, controls, _ = load_suite(suite)
    root = DATA.parent / "0.9" if panel == "transfer" else DATA
    data = json.loads((root / f"{run}.json").read_bytes())
    rows = TypeAdapter(list[Receipt]).validate_python(data["results"])
    warm = TypeAdapter(list[Receipt]).validate_python(data["warm_results"])
    assert [r.id for r in rows] == [q.id for q in [*cases, *controls]]
    for r, q in zip(rows[: len(cases)], cases, strict=True):
        assert r.domain == q.domain
        if not r.issues:
            assert r.status == "complete" and r.answer_ids and r.evidence_hash
            assert r.hosts or r.source_hits
    successful = [r for r in rows[: len(cases)] if not r.issues]
    for initial, cached in zip(successful, warm, strict=True):
        assert initial.id == cached.id
        if not cached.issues:
            assert not cached.hosts and cached.status == "complete"
            assert initial.answer_ids == cached.answer_ids
            assert initial.evidence_hash == cached.evidence_hash
    for receipt, control in zip(rows[len(cases) :], controls, strict=True):
        assert receipt.domain == "control"
        if receipt.hosts:
            assert "unsolicited-request" in receipt.issues
        if not receipt.issues:
            assert receipt.status == control.status and not receipt.hosts
    args = argparse.Namespace(
        suite=suite, tokens=True, baseline=False, output=tmp_path / "run.json"
    )
    assert report(rows, warm, args) == data["passed"]
    generated = json.loads(args.output.read_bytes())
    for key in generated.keys() - {"version", "completed_at"}:
        assert data[key] == generated[key]


def test_transfer_panel_requires_original_inputs_and_records_every_miss():
    from hashlib import sha256

    from verify_selections import PANELS, Trial, verify

    suite, report = PANELS["0.9"]
    names = set()
    for line in (suite / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        assert sha256((suite / name).read_bytes()).hexdigest() == digest
        names.add(name)
    assert names == {"questions.json", "controls.json", "identities.json", "proof.json"}
    run = Trial.model_validate_json(report.read_bytes())
    instructions = report.with_name("agent-instructions.txt").read_bytes()
    assert run.instruction_sha256 == sha256(instructions).hexdigest()
    checked = verify(run, suite)
    assert len(checked) == len({row.response_sha256 for _, row in checked.values()}) == 98
    assert sum(len(row.fields) for _, row in checked.values()) == 344
    assert run.controls.passed == 37
    assert run.controls.reads == 1 and run.controls.publisher_attempts == 0
    assert not run.questions.bad_citations
    with pytest.raises(ValueError, match="Suite changed"):
        verify(run, PANELS["0.6"][0])


def test_replayed_agent_decisions_cover_the_same_targets_and_count_all_attempts():
    from agent_trial import Report
    from checks import Case, load_suite
    from compare_runs import question_sha256, suite_sha256
    from verify_selections import PANELS, counts

    suite, original = PANELS["0.9"]
    cases, controls, _ = load_suite(suite)
    targets = TypeAdapter(list[Target]).validate_json((suite / "proof.json").read_bytes())
    expected = {target.id: target.record_id for target in targets}
    run = Report.model_validate_json(original.with_name("agent-replay.json").read_bytes())
    assert run.suite_sha256 == suite_sha256(suite)
    assert run.questions == counts(run.results[: len(cases)])
    assert run.controls == counts(run.results[len(cases) :])
    for item, result in zip([*cases, *controls], run.results, strict=True):
        assert (result.id, result.question) == (item.id, item.question)
        assert result.question_sha256 == question_sha256(item.question)
        if isinstance(item, Case):
            if not result.issues:
                assert result.outcome == "answered" and result.selected == expected[item.id]
                assert result.read and result.reads > 0 and result.publisher_attempts > 0
                assert result.capture_sha256 and re.fullmatch("[a-f0-9]{64}", result.capture_sha256)
        else:
            if result.reads or result.publisher_attempts:
                assert "unsolicited-request" in result.issues
            if not result.issues:
                assert result.outcome == item.status
    assert run.passed == (
        run.questions.passed >= 90
        and run.controls.passed >= 38
        and not run.controls.reads
        and not run.controls.publisher_attempts
        and not run.questions.bad_citations
        and not run.controls.bad_citations
    )


def test_agent_results_require_witnessed_targets_and_report_the_control_misses():
    from verify_selections import DATA as TRIAL_DATA
    from verify_selections import Trial, verify

    trial = Trial.model_validate_json(TRIAL_DATA.read_bytes())
    checked = verify(trial)
    assert len(checked) == len({selection.selected for _, selection in checked.values()}) == 100
    assert len({selection.response_sha256 for _, selection in checked.values()}) == 100
    assert sum(len(choice.fields) for _, choice in checked.values()) == 312
    assert trial.controls.passed == 35
    assert trial.controls.publisher_attempts == 2 and trial.controls.reads == 3


def test_selection_checker_rejects_a_different_subject_field_or_publisher():
    from verify_selections import DATA as TRIAL_DATA
    from verify_selections import Trial, verify

    trial = Trial.model_validate_json(TRIAL_DATA.read_bytes())
    pairs = list(verify(trial).values())
    prompt, selected = pairs[0]
    for update in (
        {"selected": pairs[1][1].selected},
        {"fields": {}},
        {"hosts": ["example.com"]},
    ):
        changed = trial.model_copy(deep=True)
        changed.results[0] = selected.model_copy(update=update)
        with pytest.raises(ValueError, match=prompt.id):
            verify(changed)


@pytest.mark.parametrize("panel", ["unseen", "holdout", "transfer"])
def test_independent_identity_results_keep_every_pair(panel):
    from checks import load_suite
    from identities import score

    _, _, pairs = load_suite(SUITES / panel)
    root = DATA.parent / "0.9" if panel == "transfer" else DATA
    published = json.loads((root / f"{panel}-identity.json").read_bytes())
    assert len(pairs) == len(published["results"]) == 100
    assert score(pairs) == published
