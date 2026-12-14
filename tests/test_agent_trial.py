"""Exercise the public record-selection runner without publisher requests."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

SCRIPTS = Path(__file__).parents[1] / "scripts/acceptance"


@pytest.fixture(autouse=True)
def runner_path(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))


def test_an_answer_must_bind_a_record_to_its_own_question():
    from agent_trial import Pick

    valid = {"slot": "01", "outcome": "answered", "read": "01-03", "record_id": "artic:16568"}
    assert Pick.model_validate(valid).record_id == "artic:16568"
    for changes in ({"read": "02-01"}, {"read": "01-21"}, {"record_id": None}, {"outcome": "miss"}):
        with pytest.raises(ValidationError):
            Pick.model_validate({**valid, **changes})


async def test_trial_keeps_prompts_blind_and_grades_attempts_even_when_no_lookup_ran(
    tmp_path, monkeypatch
):
    from agent_trial import Control, Report, grade, main, panels, prepare, read

    root = tmp_path / "run"
    prepare(root)
    groups = panels()
    assert len(groups) == 10
    for key, batch in groups.items():
        area = root / key
        content = json.loads((area / "prompts.json").read_bytes())
        assert len(content) == 14
        assert all(set(row) == {"question", "slot"} for row in content)
        answers = [
            {"slot": slot, "outcome": q.status if isinstance(q, Control) else "miss"}
            for slot, q in batch.items()
        ]
        (area / "answers.json").write_text(json.dumps(answers))
    report = grade(root)
    assert not report.passed and report.questions.passed == 0 and report.controls.passed == 40
    slot = next(k for k, q in groups["a01"].items() if isinstance(q, Control))
    await read(
        root / "a01", slot,
        '{"provider":"itunes","capability":"apps.get","options":{"app_id":570060128}}',
    )
    updated = grade(root)
    assert updated.controls.passed == 39 and updated.controls.reads == 1
    assert updated.controls.publisher_attempts == 0
    assert sum("unsolicited-request" in r.issues for r in updated.results) == 1
    output = tmp_path / "result.json"
    monkeypatch.setattr("sys.argv", ["agent_trial", "score", str(root), "--output", str(output)])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 1
    assert Report.model_validate_json(output.read_bytes()) == updated
    (root / "a01/prompts.json").write_text("[]")
    with pytest.raises(ValueError, match="changed questions"):
        grade(root)
