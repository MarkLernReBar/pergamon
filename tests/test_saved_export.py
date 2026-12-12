"""Export a saved report offline: csv replay, strict next request and refresh changes."""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.exports import ExportError
from pergamon.questions import Report
from pergamon.tables import finish, query_digest

Q = "What charity has EIN 13-1684331?"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def chicago_report() -> Path:
    path = os.environ.get("PERGAMON_CHICAGO_REPORT")
    if not path:
        pytest.skip("Set PERGAMON_CHICAGO_REPORT to the verified 50-operator acceptance result")
    return Path(path)


@pytest.fixture
def published(settings):
    records = ["First published name"]

    def upstream(request: httpx.Request) -> httpx.Response:
        if records[-1] is None:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "organization": {
                    "ein": 131684331,
                    "name": records[-1],
                    "city": "New York",
                    "state": "NY",
                }
            },
        )

    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(upstream), resolve_dns=False)
    ) as api:
        yield api, records


def save(tmp_path: Path, document: dict, name: str = "report.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def refused(capsys, argv: list[str]) -> tuple[int, ExportError]:
    code = main(argv)
    out, err = capsys.readouterr()
    assert out == "", "A refusal must not write stdout"
    return code, ExportError.model_validate_json(err)


def test_export_replays_the_real_saved_report_offline(capsys, chicago_report):
    report = Report.model_validate(json.loads(chicago_report.read_text(encoding="utf-8")))
    assert main(["export", str(chicago_report)]) == 3  # partial, exactly what refresh exits
    first = capsys.readouterr().out
    assert main(["export", str(chicago_report)]) == 3
    assert capsys.readouterr().out == first  # a byte-stable replay
    rows = list(csv.DictReader(io.StringIO(first)))
    assert len(rows) == len(report.rows) == 50
    assert {"row_key", "account_number", "address", "approval_date"} <= rows[0].keys()
    cell = report.rows[0].fields["license_id"]
    provenance = report.sources[cell.source].provenance
    assert provenance is not None
    refs = json.loads(rows[0]["field_sources"])
    assert refs["license_id"]["record_id"] == cell.record_id
    assert rows[0]["license_id"] == cell.value
    assert refs["license_id"]["source_urls"] == list(provenance.source_urls)
    assert rows[0]["research_status"] == "partial" and rows[0]["scope"]


def test_export_recipe_repeats_the_saved_question_and_limits(published, tmp_path, capsys):
    api, _ = published
    original = api.post("/v1/ask", json={"question": Q, "limit": 1, "max_calls": 5}).json()
    assert main(["export", str(save(tmp_path, original)), "--format", "recipe"]) == 0
    recipe = json.loads(capsys.readouterr().out)
    assert recipe["kind"] == "recipe" and recipe["operation"] == "refresh"
    request = recipe["request"]
    assert request["question"] == Q
    assert request["limit"] == 1 and request["max_calls"] == 5
    assert request["fresh"] is True and request["preview"] is False
    assert request["previous"]["query_hash"] == original["snapshot"]["query_hash"]
    # The emitted request is a complete next run: only unchanged content, no fresh source.
    followed = api.post("/v1/ask", json=request).json()
    assert followed["status"] == "complete"
    assert followed["changes"]["unchanged"] == 1 and followed["changes"]["changed"] == []


def test_export_changes_keeps_only_changed_cited_rows(published, tmp_path, capsys):
    api, records = published
    original = api.post("/v1/ask", json={"question": Q}).json()
    records.append("Renamed Foundation")
    request = {**original["recipe"], "previous": original["snapshot"], "fresh": True}
    refreshed = api.post("/v1/ask", json=request).json()
    assert refreshed["changes"]["changed"] == [original["rows"][0]["key"]]
    exit_code = main(["export", str(save(tmp_path, refreshed)), "--format", "changes"])
    assert exit_code == 0
    document = json.loads(capsys.readouterr().out)
    assert document["kind"] == "changes" and document["status"] == "complete"
    assert document["operation"] == "comparison"
    assert document["snapshot"]["query_hash"] == refreshed["snapshot"]["query_hash"]
    assert document["changes"]["changed"] == [original["rows"][0]["key"]]
    assert document["changes"]["added"] == [] and document["changes"]["removed"] == []
    assert document["changes"]["unobserved"] == [] and document["changes"]["unchanged"] == 0
    (row,) = document["rows"]
    assert row["key"] == original["rows"][0]["key"]
    assert row["fields"]["title"]["value"] == "Renamed Foundation"
    # Field references stay accurate: indices are renumbered onto the sources kept.
    cited = {cell["source"] for cell in row["fields"].values()}
    assert cited == set(range(len(document["sources"])))
    assert len(document["sources"]) <= len(refreshed["sources"])
    title = row["fields"]["title"]
    source = document["sources"][title["source"]]
    assert source["records"][0]["title"] == title["value"]
    first_source = refreshed["sources"][0]["provenance"]["source_urls"]
    assert source["provenance"]["source_urls"] == first_source


def test_export_changes_is_honest_about_no_changes(published, tmp_path, capsys):
    api, _ = published
    original = api.post("/v1/ask", json={"question": Q}).json()
    request = {**original["recipe"], "previous": original["snapshot"], "fresh": True}
    stable = api.post("/v1/ask", json=request).json()
    assert main(["export", str(save(tmp_path, stable)), "--format", "changes"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["rows"] == [] and document["sources"] == []
    assert document["changes"] == {
        "added": [],
        "changed": [],
        "removed": [],
        "unobserved": [],
        "unchanged": 1,
    }


def test_export_rejects_previews_and_recordless_results(published, tmp_path, capsys):
    api, records = published
    preview = api.post("/v1/ask", json={"question": Q, "preview": True}).json()
    path = save(tmp_path, preview, "preview.json")
    for kind in ("csv", "recipe", "changes"):
        code, error = refused(capsys, ["export", str(path), "--format", kind])
        assert code == 2 and error.code == "not_a_result"
    records.append(None)
    failed = api.post("/v1/ask", json={"question": Q}).json()
    assert failed["status"] == "failed"
    code, error = refused(capsys, ["export", str(save(tmp_path, failed, "failed.json"))])
    assert code == 2 and error.code == "not_a_result" and "failed" in error.message


def test_export_refuses_a_first_run_as_a_comparison(published, tmp_path, capsys):
    api, _ = published
    first = api.post("/v1/ask", json={"question": Q}).json()
    code, error = refused(capsys, ["export", str(save(tmp_path, first)), "--format", "changes"])
    assert code == 2 and error.code == "no_comparison"


def test_export_refuses_to_invent_a_table_for_an_empty_window(published, tmp_path, capsys):
    api, _ = published
    document = api.post("/v1/ask", json={"question": Q}).json()
    # The shape finish() writes when a supported search matched nothing.
    window = Report.model_validate({**document, "status": "empty", "rows": []})
    empty = finish(window, window.recipe).model_dump(mode="json")
    path = save(tmp_path, empty, "empty.json")
    code, error = refused(capsys, ["export", str(path)])
    assert code == 4 and error.code == "no_rows"
    assert refused(capsys, ["export", str(path), "--format", "changes"])[1].code == "no_comparison"
    code = main(["export", str(path), "--format", "recipe"])
    assert code == 4  # the empty status keeps its exit code
    recipe = json.loads(capsys.readouterr().out)
    assert recipe["operation"] == "refresh"  # an exhaustive empty baseline is comparable
    assert recipe["request"]["previous"]["entries"] == {}


def test_export_rejects_bad_input_and_tampered_snapshots(published, tmp_path, capsys):
    code, error = refused(capsys, ["export", str(tmp_path / "absent.json")])
    assert code == 2 and error.code == "missing_input"
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    code, error = refused(capsys, ["export", str(broken)])
    assert code == 2 and error.code == "invalid_json"
    code, error = refused(capsys, ["export", str(save(tmp_path, {"rows": []}, "other.json"))])
    assert code == 2 and error.code == "invalid_report"
    api, _ = published
    document = api.post("/v1/ask", json={"question": Q}).json()
    recipe = Report.model_validate(document).recipe
    document["snapshot"]["query_hash"] = query_digest(recipe.model_copy(update={"max_calls": 19}))
    code, error = refused(capsys, ["export", str(save(tmp_path, document, "moved.json"))])
    assert code == 2 and error.code == "snapshot_mismatch"


def test_export_rejects_stored_changes_that_disagree(published, tmp_path, capsys):
    api, records = published
    original = api.post("/v1/ask", json={"question": Q}).json()
    records.append("Renamed Foundation")
    request = {**original["recipe"], "previous": original["snapshot"], "fresh": True}
    refreshed = api.post("/v1/ask", json=request).json()
    refreshed["changes"]["unchanged"] = 7
    code, error = refused(capsys, ["export", str(save(tmp_path, refreshed)), "--format", "changes"])
    assert code == 2 and error.code == "invalid_report" and "disagree" in error.message


def test_export_reads_stdin_without_touching_files(published, capsys, monkeypatch):
    api, _ = published
    doc = api.post("/v1/ask", json={"question": Q}).text
    monkeypatch.setattr(sys, "stdin", io.StringIO(doc))
    assert main(["export", "-", "--format", "csv"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert len(rows) == 1 and rows[0]["research_status"] == "complete"


def test_export_entry_point_runs_from_a_pipe(published):
    api, _ = published
    doc = api.post("/v1/ask", json={"question": Q}).text
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-m", "pergamon", "export", "-", "--format", "csv"],
        input=doc,
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.startswith("row_key,")
    assert len(list(csv.DictReader(io.StringIO(result.stdout)))) == 1
