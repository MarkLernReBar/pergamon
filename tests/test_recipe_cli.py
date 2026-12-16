"""A portable recipe file runs through the workflow CLI exactly as the inline arguments do."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

import pergamon.cli as cli
from pergamon.cli import main
from pergamon.workflow_models import WorkflowInfo, WorkflowReport, WorkflowRequest
from pergamon.workflows import list_workflows

INFOS = list_workflows()
PAPER = {"workflow": "paper", "inputs": {"doi": "10.1000/test"}, "limit": 3}


def recipe_of(info: WorkflowInfo) -> dict[str, object]:
    return info.example.model_dump(
        mode="json", exclude={"preview", "fresh", "previous"}, exclude_none=True
    )


@pytest.fixture(autouse=True)
def filings_store(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Financials validates its starting call against a configured local store file."""
    store = tmp_path_factory.mktemp("filings")
    (store / "public_filings.sqlite").touch()
    monkeypatch.setenv("PERGAMON_FILINGS_DIR", str(store))


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[WorkflowRequest]:
    """Record the request that would reach the publishers, and fail if none should."""
    seen: list[WorkflowRequest] = []

    async def fake(service: object, request: WorkflowRequest, request_id: str) -> WorkflowReport:
        seen.append(request)
        raise AssertionError("A publisher call was made")

    monkeypatch.setattr(cli, "run_workflow", fake)
    return seen


def write(tmp_path: Path, document: object) -> str:
    path = tmp_path / "recipe.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return str(path)


def error(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    result: dict[str, str] = json.loads(capsys.readouterr().err)
    return result


def test_there_are_thirteen_real_examples():
    assert len(INFOS) == 13


@pytest.mark.parametrize("info", INFOS, ids=lambda info: info.id)
def test_every_example_previews_from_a_file_offline(info, tmp_path, capsys):
    path = write(tmp_path, recipe_of(info))
    assert main(["workflow", "--recipe", path, "--preview"]) == 0
    report = WorkflowReport.model_validate_json(capsys.readouterr().out)
    assert report.status == "preview" and report.calls
    assert report.recipe.workflow == info.id and report.recipe.limit == info.example.limit


@pytest.mark.parametrize("info", INFOS, ids=lambda info: info.id)
def test_file_and_inline_requests_are_the_same(info, tmp_path, capsys):
    document = recipe_of(info)
    inline = ["workflow", info.id, "--inputs", json.dumps(document["inputs"]),
              "--limit", str(document["limit"]), "--preview"]
    assert main(inline) == 0
    expected = capsys.readouterr().out
    assert main(["workflow", "--recipe", write(tmp_path, document), "--preview"]) == 0
    assert capsys.readouterr().out == expected


def test_stdin_matches_a_file_and_the_limit_defaults_to_five(
    tmp_path, capsys, monkeypatch
):
    bare = {"workflow": PAPER["workflow"], "inputs": PAPER["inputs"]}
    assert main(["workflow", "--recipe", write(tmp_path, bare), "--preview"]) == 0
    from_file = capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(bare)))
    assert main(["workflow", "--recipe", "-", "--preview"]) == 0
    assert capsys.readouterr().out == from_file
    assert json.loads(from_file)["recipe"]["limit"] == 5


def test_a_run_sends_the_same_request_as_inline_and_honours_fresh(tmp_path, calls):
    inputs = json.dumps(PAPER["inputs"])
    for argv in (
        ["workflow", "paper", "--inputs", inputs, "--limit", "3", "--fresh"],
        ["workflow", "--recipe", write(tmp_path, PAPER), "--fresh"],
    ):
        with pytest.raises(AssertionError):
            main(argv)
    inline, from_file = calls
    assert from_file == inline and from_file.fresh and not from_file.preview


def test_csv_format_is_accepted_on_a_recipe_run(tmp_path, calls):
    with pytest.raises(AssertionError):
        main(["workflow", "--recipe", write(tmp_path, PAPER), "--format", "csv"])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "extra",
    [{"preview": True}, {"fresh": True}, {"previous": None}, {"limit_per": 2}, {"name": "x"}],
)
def test_extra_keys_in_the_file_are_rejected(extra, tmp_path, capsys, calls):
    assert main(["workflow", "--recipe", write(tmp_path, {**PAPER, **extra})]) == 2
    failure = error(capsys)
    assert failure["code"] == "invalid_request" and next(iter(extra)) in failure["message"]
    assert not calls


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ("{not json", "not JSON"),
        ("[1, 2]", "JSON object"),
        ('"paper"', "JSON object"),
        ({"workflow": "paper"}, "inputs"),
        ({"inputs": PAPER["inputs"]}, "workflow"),
        ({"workflow": "nonesuch", "inputs": {}}, "nonesuch"),
        ({"workflow": "paper", "inputs": {"doi": "10.1000/x", "extra": 1}}, "extra"),
        ({**PAPER, "limit": 21}, "limit"),
        ({**PAPER, "limit": 0}, "limit"),
    ],
)
def test_invalid_content_is_refused_before_any_publisher_call(
    document, message, tmp_path, capsys, calls
):
    assert main(["workflow", "--recipe", write(tmp_path, document)]) == 2
    failure = error(capsys)
    assert failure["code"] == "invalid_request" and message in failure["message"]
    assert not calls


def test_unreadable_files_name_the_problem(tmp_path, capsys, calls):
    assert main(["workflow", "--recipe", str(tmp_path / "missing.json")]) == 2
    assert "Cannot read recipe" in error(capsys)["message"]
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe\x00")
    assert main(["workflow", "--recipe", str(binary)]) == 2
    assert "Cannot read recipe" in error(capsys)["message"]
    assert not calls


@pytest.mark.parametrize(
    "overrides",
    [["paper"], ["--inputs", "{}"], ["--limit", "2"], ["paper", "--inputs", "{}", "--limit", "2"]],
)
def test_name_inputs_and_limit_cannot_override_a_file(overrides, tmp_path, capsys, calls):
    assert main(["workflow", *overrides, "--recipe", write(tmp_path, PAPER)]) == 2
    assert "supplies its own" in error(capsys)["message"]
    assert not calls


@pytest.mark.parametrize("other", [["--refresh", "report.json"], ["--export", "rows.json"]])
def test_recipe_conflicts_with_refresh_and_export(other, tmp_path, capsys, calls):
    with pytest.raises(SystemExit) as stop:
        main(["workflow", "--recipe", write(tmp_path, PAPER), *other])
    assert stop.value.code == 2 and "not allowed with" in capsys.readouterr().err
    assert not calls
