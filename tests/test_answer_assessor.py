"""Prove the grader rejects plausible errors, orphaned claims and padded answers."""

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from acceptance.checks import (  # noqa: E402
    Case,
    Check,
    baseline_answer,
    inspect_answer,
)

from pergamon.research import SourceResult  # noqa: E402


@pytest.fixture
def example():
    case = Case.model_validate(
        {
            "id": "example",
            "question": "What is the name and state for this nonprofit?",
            "domain": "nonprofits",
            "expect": [
                {
                    "host": "example.org",
                    "checks": [
                        {"path": "title", "op": "contains", "value": "Maple Community"},
                        {"path": "facts.address.state", "op": "eq", "value": "NY"},
                    ],
                }
            ],
        }
    )
    source = SourceResult.model_validate(
        {
            "call": {"provider": "nonprofits", "capability": "organizations.search"},
            "status": "ok",
            "provenance": {
                "source_urls": ["https://example.org/api/foundations"],
                "fetched_at": "2026-12-12T16:45:00Z",
                "upstream_status": 200,
            },
            "records": [
                {
                    "id": "one",
                    "kind": "organization",
                    "title": "Maple Community Foundation",
                    "facts": {"address": {"state": "NY"}},
                },
                {
                    "id": "two",
                    "kind": "organization",
                    "title": "Maple Council",
                    "facts": {"address": {"state": "MA"}},
                },
            ],
        }
    )
    return case, baseline_answer([source], "complete")


def test_lead_answer_and_citations_must_both_match(example):
    case, answer = example
    assert not inspect_answer(case, answer)
    answer.rows[0].fields["facts"].value = {"address": {"state": "MA"}}
    assert "bad-citation:0/facts" in inspect_answer(case, answer)


def test_do_not_join_over_unrelated_rows(example):
    case, answer = example
    case.expect[0].checks[1].value = "MA"
    cell = answer.rows[0].fields["facts"]
    cell.record_id = "two"
    cell.value = {"address": {"state": "MA"}}
    assert inspect_answer(case, answer) == ["wrong-answer:0"]


def test_incidental_match_in_search_results_does_not_count(example):
    case, answer = example
    answer.sources[0].records.reverse()
    different = baseline_answer(answer.sources, "complete")
    different.rows.extend(answer.rows)
    assert inspect_answer(case, different) == ["wrong-answer:0"]


@pytest.mark.parametrize("status", ["failed", "partial", "preview", "empty", "clarify"])
def test_credit_requires_complete_answer(example, status):
    case, answer = example
    answer.status = status
    assert inspect_answer(case, answer) == ["status:" + status]


@pytest.mark.parametrize("defect", ["missing", "wrong_host", "http500", "candidate", "uncited"])
def test_credit_requires_evidence(example, defect):
    case, answer = example
    src = answer.sources[0]
    if defect == "missing":
        src.provenance = None
    elif defect == "wrong_host":
        src.provenance.source_urls = ["https://example.org.unrelated.invalid/api"]
    elif defect == "http500":
        src.provenance.upstream_status = 500
    elif defect == "candidate":
        answer.rows[0].fields["facts"].confidence = "candidate"
    else:
        del answer.rows[0].fields["facts"]
    assert inspect_answer(case, answer)


def test_measures_require_numbers_and_correct_magnitude():
    check = Check(path="facts.amount", op="near", value=100000, tolerance=0.1)
    assert check.accepts(100000.05)
    assert all(not check.accepts(v) for v in (10, "100000", None, False, float("nan")))
    assert not Check(path="facts.count", op="eq", value=1).accepts(True)
    assert Check(path="facts.total", op="eq", value=0).accepts(0)
    assert not Check(path="facts.value", op="between", value=[-1, 1]).accepts("0")
    with pytest.raises(ValidationError):
        Check(path="facts.title", op="contains", value="")


def test_protocol_ignores_embedded_options_and_requires_real_answers():
    from acceptance.checks import Case

    with pytest.raises(ValidationError):
        Case.model_validate(
            {
                "id": "leak",
                "question": "Find a record",
                "domain": "companies",
                "expect": [
                    {
                        "host": "example.org",
                        "checks": [
                            {"path": "title", "op": "contains", "value": "expected"},
                            {"path": "id", "op": "eq", "value": "example:1"},
                        ],
                    }
                ],
                "options": {"query": "expected"},
            }
        )


def test_an_incidental_record_inside_the_selected_row_does_not_count(example):
    case, answer = example
    answer.sources[0].records.reverse()
    different = baseline_answer(answer.sources, "complete")
    different.rows[0].fields.update({"reference_" + k: v for k, v in answer.rows[0].fields.items()})
    assert inspect_answer(case, different) == ["wrong-answer:0"]


def test_each_required_record_needs_its_own_selection(example):
    case, answer = example
    second = case.expect[0].model_copy(deep=True)
    second.checks[0].value = "Maple Council"
    second.checks[1].value = "MA"
    case.expect.append(second)
    answer.sources[0].records.reverse()
    other = baseline_answer(answer.sources, "complete")
    answer.rows[0].fields.update({"other_" + k: v for k, v in other.rows[0].fields.items()})
    assert inspect_answer(case, answer) == ["wrong-answer:1"]
    answer.rows.extend(other.rows)
    assert not inspect_answer(case, answer)


def test_invented_publisher_and_record_links_cannot_support_an_answer(example):
    case, answer = example
    missing = "https://made-up.invalid/some-path"
    answer.sources[0].records[0].url = missing
    modified = baseline_answer(answer.sources, "complete")
    assert "bad-citation:0/url" in inspect_answer(case, modified)


async def test_publisher_urls_and_freshness_are_bound_to_observed_responses(example, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import httpx

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts/acceptance"))
    from acceptance.questions import Wire

    _, answer = example
    seen = Wire()
    source = answer.sources[0].provenance
    req = httpx.Request("GET", source.source_urls[0])
    await seen.count(req)
    source.fetched_at = datetime.now(UTC)
    await seen.received(httpx.Response(503, request=req))
    assert seen.verify(answer) == ["bad-citation:0/unobserved-url"]
    await seen.received(httpx.Response(200, request=req))
    assert seen.verify(answer) == []
    source.source_urls.append(str(req.url) + "?fake=1")
    assert seen.verify(answer) == ["bad-citation:0/unobserved-url"]
    source.source_urls.pop()
    source.fetched_at = seen.started - timedelta(seconds=1)
    assert seen.verify(answer) == ["bad-citation:0/outside-run"]
