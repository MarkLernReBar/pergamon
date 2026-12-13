"""A package is identified by what its own record says, not by a keyword that resembles a name.

The catalogs and projects below are invented, so each rule is exercised without a real
registry and without any network read:

* a name stated in apposition or by a naming act is only a candidate until the record
  behind it publishes the description the request gives;
* a description is searched as written and judged by how much of it each hit's own text
  carries, so a longer description that mentions everything is not a better match;
* copies of one description are told apart by name lineage, then by a wide gap in usage,
  and are otherwise reported as candidates, never as one confident answer;
* an identifier the request rules out is never the answer.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.packages import PackageIdentity, _derives, _names, _subject, interpret
from pergamon.questions import Report


def _app(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    settings.enable_ask = True
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> Report:
    response = api.post("/v1/ask", json={"question": question, "fresh": True})
    return Report.model_validate_json(response.raise_for_status().content)


def _cells(report: Report) -> set[str]:
    return {cell.confidence for row in report.rows for cell in row.fields.values()}


def _pypi(info: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"info": info})


# --------------------------------------------------------------------------- stated names


def test_a_name_in_apposition_is_read_from_its_own_record(settings: Settings) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "pypi.org"
        paths.append(request.url.path)
        return _pypi(
            {
                "name": "quillmark",
                "summary": "Lightweight markup renderer",
                "license_expression": "Apache-2.0",
                "keywords": "markup, render",
            }
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "Which license expression does PyPI list for quillmark, the lightweight markup "
            "renderer for Python?",
        )
    assert paths == ["/pypi/quillmark/json"]
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["quillmark"]
    assert report.rows[0].fields["license_expression"].value == "Apache-2.0"


def test_a_stated_name_whose_record_describes_something_else_is_not_an_answer(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _pypi({"name": "quillmark", "summary": "Valve controller firmware tools"})

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "Which license expression does PyPI list for quillmark, the lightweight markup "
            "renderer for Python?",
        )
    assert report.status != "complete"
    assert _cells(report) <= {"candidate"}
    assert any("does not" in note for note in report.coverage.limitations)


def test_a_multiword_name_is_tried_as_one_identifier(settings: Settings) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return _pypi(
            {
                "name": "blueheron2",
                "summary": "Image tiling",
                "keywords": "raster, mosaic, tiles",
            }
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "What is the PyPI project name of the Python library for tiling raster images "
            "known as Blue Heron 2, and what does its summary line say?",
        )
    assert paths == ["/pypi/blueheron2/json"]
    assert [row.key for row in report.rows] == ["blueheron2"]
    assert report.status == "complete"


def test_description_words_that_start_with_capitals_are_not_removed_as_a_name() -> None:
    subject = _subject("Which Packagist package is described as the Rapid Unit Testing toolkit?")
    assert subject is not None
    assert subject.clauses == (("Rapid", "Unit", "Testing", "toolkit"),)
    assert not any(name.strong for name in subject.names)


# --------------------------------------------------------------------------- descriptions


def _npm(*items: tuple[str, str, int]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "objects": [
                {
                    "package": {"name": name, "description": text, "links": {}, "keywords": []},
                    "downloads": {"monthly": downloads, "weekly": downloads // 4},
                }
                for name, text, downloads in items
            ],
            "total": len(items),
        },
    )


def test_a_description_is_judged_by_the_text_each_hit_publishes(settings: Settings) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "registry.npmjs.org"
        calls.append(request.url.path)
        if request.url.path.endswith("/latest"):
            return httpx.Response(
                200,
                json={
                    "name": "tickwise",
                    "description": "A tiny scheduler for deferred tasks",
                    "license": "ISC",
                    "homepage": "https://example.invalid/tickwise",
                },
            )
        return _npm(
            ("cronish", "Cron expression parser and runner for scheduled jobs", 9_000_000),
            (
                "tasklab",
                "A toolbox of utilities: queues, tiny helpers, a scheduler, retries, deferred "
                "tasks, throttles, debouncers, pools and more",
                800_000,
            ),
            ("tickwise", "A tiny scheduler for deferred tasks", 20_000),
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "Which npm package is described as a tiny scheduler for deferred tasks, and what "
            "license does it carry?",
        )
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["tickwise"]
    # The search hit carries no licence, so the project's own record was read for it.
    assert report.rows[0].fields["license"].value == "ISC"
    assert "/tickwise/latest" in calls


def _crates(*items: tuple[str, str, int]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "crates": [
                {"id": name, "name": name, "description": text, "downloads": downloads}
                for name, text, downloads in items
            ],
            "meta": {"total": len(items)},
        },
    )


def test_copies_of_one_description_resolve_to_the_name_the_others_extend(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "crates.io"
        return _crates(
            ("tidal-mirror", "Lock-free ring buffers for audio threads", 40),
            ("old-tidal", "Lock-free ring buffers for audio threads", 40),
            ("tidal", "Lock-free ring buffers for audio threads", 40),
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "Which Rust crate provides lock-free ring buffers for audio threads?",
        )
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["tidal"]
    assert any("republish" in note for note in report.coverage.limitations)


@pytest.mark.parametrize(
    ("leader", "follower", "decided"),
    [(5_000_000, 4_000, True), (5_000, 4_000, False)],
)
def test_usage_separates_equal_descriptions_only_by_a_wide_margin(
    settings: Settings, leader: int, follower: int, decided: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "total": 2,
                "results": [
                    {"name": name, "description": "Fast async mailer", "downloads": downloads}
                    for name, downloads in (("north/courier", leader), ("south/postal", follower))
                ],
            },
        )

    with _app(settings, handler) as api:
        report = _ask(
            api, "Which Packagist package is described as the fast async mailer for PHP?"
        )
    if decided:
        assert report.status == "complete"
        assert [row.key for row in report.rows] == ["north/courier"]
    else:
        assert report.status != "complete"
        assert {row.key for row in report.rows} == {"north/courier", "south/postal"}
        assert _cells(report) == {"candidate"}


def test_an_identifier_the_request_rules_out_is_not_the_answer(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "total": 2,
                "results": [
                    {
                        "name": "acme/legacy-mailer",
                        "description": "Asynchronous mail client library",
                        "downloads": 9_000_000,
                    },
                    {
                        "name": "acme/mailer",
                        "description": "Asynchronous mail client library",
                        "downloads": 90,
                    },
                ],
            },
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "On Packagist, which package is the asynchronous mail client library from Acme, as "
            "opposed to the deprecated acme/legacy-mailer?",
        )
    assert [row.key for row in report.rows] == ["acme/mailer"]


def test_a_description_no_record_supports_is_never_answered_from_a_lone_keyword(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"name": "testing", "info": "Just a test.", "project_uri": "https://x.invalid"}],
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "Which Ruby gem is the behaviour-driven development testing framework known as "
            "Parsley, and what is its gem page?",
        )
    assert report.status != "complete"
    assert _cells(report) <= {"candidate"}


# --------------------------------------------------------------------------- routing limits


def test_requests_without_a_described_project_keep_their_established_route() -> None:
    for question in (
        "What license does the npm package left-pad declare?",
        "Which Ruby gem is explained in the attached specification?",
        "How many weekly downloads does the Node.js library have in total?",
        "What does the PyPI project named Rich publish as its description?",
        "Which Node.js library fuses the words 'amber' and 'field' into one name?",
    ):
        assert not isinstance(interpret(question), PackageIdentity), question


def test_usage_and_generality_claims_keep_their_established_ranking() -> None:
    for question in (
        "For application testing, PHP projects typically install one package. Which?",
        "Our Node.js service needs a general-purpose logger, not one tied to a single "
        "transport. Which package should the team use?",
    ):
        assert _subject(question) is None, question


def test_names_come_from_naming_acts_and_apposition_before_capitalised_words() -> None:
    names = _names(
        "Which gem, known as Sorbet Rails 3, is in the Foo project, and what is gem, the thing?",
        "rubygems",
    )
    assert [name.cue for name in names] == sorted(name.cue for name in names)
    assert names[0].variants[0] == "sorbetrails3"


def test_a_name_republished_in_another_namespace_derives_from_the_root() -> None:
    assert _derives("@scope/commander", "commander")
    assert _derives("commander-plus", "commander")
    assert _derives("safe-commander", "commander")
    assert _derives("Net4x.Serilog.Library", "Serilog")
    assert not _derives("commander", "@scope/commander")
    assert not _derives("commanders", "commander")
