import io
import json

from pergamon.cli import main

TASK = (
    "Which Texas schools and libraries requested internet service for FY 2027 "
    "from Dec 8 to 14, 2026?"
)


def test_workflow_plan_and_preview_are_reusable(capsys, monkeypatch):
    assert main(["plan", TASK]) == 0
    plan = capsys.readouterr().out
    assert main(["records", plan, "--preview"]) == 0
    original = capsys.readouterr().out
    assert json.loads(original)["status"] == "preview"
    assert not json.loads(original)["sources"]
    monkeypatch.setattr("sys.stdin", io.StringIO(original))
    assert main(["export", "-", "--format", "recipe"]) == 0
    portable = json.loads(capsys.readouterr().out)
    assert set(portable) == {"workflow", "inputs", "limit"}
    for recipe in [portable, json.loads(original)["recipe"]]:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(recipe)))
        assert main(["workflow", "--recipe", "-", "--preview"]) == 0
        assert capsys.readouterr().out == original
