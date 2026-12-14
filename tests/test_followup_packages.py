"""Plain-English package questions: one release by version, and descriptions told apart by text.

The projects and catalogs are invented and no test reads a network:

* a request for one release of a PyPI project is answered from that release's own record,
  and a version number is never taken for a project name;
* a registry's domain (crates.io) is the registry, not a package;
* the slot words of an answer's shape ("vendor/name") are not a project;
* a quoted description is searched as written, and a record that publishes it as written
  outranks records that only share some of its words;
* of several records that say the same thing, the one that carries more of what the request
  states, then the original the others are named after, is the answer;
* what the evidence cannot separate is returned as candidates, original first.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intent import interpret as route_for
from pergamon.intents import software_media
from pergamon.packages import _derives, _subject
from pergamon.packages import interpret as package_route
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


def _query(request: httpx.Request) -> str:
    fields = parse_qs(request.url.query.decode())
    return (fields.get("text") or fields["q"])[0]


# --------------------------------------------------------------------------- a release


def test_a_release_by_version_is_routed_to_that_release() -> None:
    for question in (
        "On PyPI, what Python version does release 1.4.2 of quillset require?",
        "What does PyPI list as the summary of version 1.4.2 of quillset?",
        "On PyPI, what is the license expression of quillset==1.4.2?",
        "On PyPI, which Python does quillset 1.4.2 need?",
        "On PyPI, which Python does quillset's 1.4.2 release need?",
    ):
        route = route_for(question)
        assert route is not None, question
        assert [(c.provider, c.capability, c.options) for c in route.calls] == [
            ("pypi", "releases.get", {"project": "quillset", "version": "1.4.2"})
        ], question


def test_a_language_version_is_not_a_project_or_a_release() -> None:
    route = route_for("On PyPI, which package describes a parser and supports Python 3.11?")
    assert route is None or all(c.capability != "releases.get" for c in route.calls)
    assert software_media._release("Which PyPI project is called quillset?") is None
    assert software_media._release("Does PyPI list Python 3.11 for the project quillset?") is None


def test_a_release_question_is_answered_from_the_release_record(settings: Settings) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "pypi.org"
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "quillset",
                    "version": "1.4.2",
                    "summary": "Typed settings for small tools",
                    "requires_python": ">=3.8",
                    "release_url": "https://pypi.org/project/quillset/1.4.2/",
                }
            },
        )

    with _app(settings, handler) as api:
        report = _ask(
            api,
            "On PyPI, what minimum Python version does release 1.4.2 of quillset require, "
            "and what is the release's one-line summary?",
        )
    assert paths == ["/pypi/quillset/1.4.2/json"]
    assert report.status == "complete"
    row = report.rows[0]
    assert row.fields["requires_python"].value == ">=3.8"
    assert row.fields["summary"].value == "Typed settings for small tools"
    assert row.fields["version"].value == "1.4.2"


def test_a_project_without_a_version_is_still_read_as_its_latest_record() -> None:
    route = route_for("What license does the PyPI project quillset have?")
    assert route is not None
    assert [(c.capability, c.options) for c in route.calls] == [
        ("packages.get", {"project": "quillset"})
    ]


# --------------------------------------------------------------------------- registry and slots


def test_a_registry_domain_is_not_a_package_name() -> None:
    route = software_media.interpret(
        'Which Rust crate offers "Zero-copy parsers for binary protocols", and which link '
        "does crates.io list for it?"
    )
    assert route is not None
    assert "valid package name" not in (route.clarify or "")
    assert software_media._explicit_name("What does crates.io say about the crate tokenwise?") == (
        "tokenwise"
    )


def test_the_registry_domain_does_not_make_a_request_plural(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "crates.io"
        if request.url.path.endswith("/crates/bytewise"):
            return httpx.Response(
                200,
                json={
                    "crate": {
                        "id": "bytewise",
                        "name": "bytewise",
                        "description": "Zero-copy parsers for binary protocols",
                        "homepage": "https://example.invalid/bytewise",
                        "downloads": 10,
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "crates": [
                    {
                        "id": "bytewise",
                        "name": "bytewise",
                        "description": "Zero-copy parsers for binary protocols",
                        "homepage": "https://example.invalid/bytewise",
                        "downloads": 10,
                    },
                    {
                        "id": "bitnibble",
                        "name": "bitnibble",
                        "description": "Bit reading helpers",
                        "downloads": 9_000,
                    },
                ],
                "meta": {"total": 2},
            },
        )

    question = (
        'Which Rust crate offers "Zero-copy parsers for binary protocols", and which link '
        "does crates.io list for it?"
    )
    assert _subject(question) is not None
    assert package_route(question) is not None
    with _app(settings, handler) as api:
        report = _ask(api, question)
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["bytewise"]


def test_the_slot_words_of_an_answer_are_not_a_stated_project() -> None:
    described = (
        'Which Packagist package is "A mailer for queued transactional messages"? '
        "Give its {slot} and its Packagist page."
    )
    for slot in ("vendor/name", "owner/repo", "vendor/package"):
        assert _subject(described.format(slot=slot)) is not None, slot
    # A real vendor/name pair is still a project the request names.
    assert _subject(described.format(slot="acme/mailbox")) is None


# --------------------------------------------------------------------------- quoted description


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


_TAGLINE = "Sort, bucket, grade, and tally scores"


def test_a_quoted_description_is_searched_as_written(settings: Settings) -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json={"name": "scorewise", "license": "MIT"})
        query = _query(request)
        queries.append(query)
        if query == _TAGLINE:
            return _npm(
                ("scorewise", _TAGLINE, 900_000),
                ("scorewise-mini", _TAGLINE, 4_000),
                ("@fork/scorewise", _TAGLINE, 300),
            )
        # A bag of the same words lands on records that only share some of them.
        return _npm(
            ("grade-table", "Tally and grade the rows of a table", 5_000),
            ("bucketeer", "Bucket values into ranges", 7_000),
        )

    with _app(settings, handler) as api:
        report = _ask(
            api, f'Which npm package is described as "{_TAGLINE}"? Give its license.'
        )
    assert queries[0] == _TAGLINE
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["scorewise"]
    assert report.rows[0].fields["license"].value == "MIT"


def test_a_quoted_description_no_record_publishes_gives_candidates(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _npm(
            ("grade-table", "Tally, grade and bucket the rows of a table", 5_000),
            ("bucketeer", "Bucket values into ranges and grade them", 7_000),
        )

    with _app(settings, handler) as api:
        report = _ask(api, f'Which npm package is described as "{_TAGLINE}"?')
    assert report.status != "complete"
    assert _cells(report) <= {"candidate"}
    assert any("publishes it as written" in note for note in report.coverage.limitations)


# --------------------------------------------------------------------------- lookalike records


def _nuget(*items: tuple[str, str]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "totalHits": len(items),
            "data": [
                {"id": name, "description": text, "tags": [], "projectUrl": None}
                for name, text in items
            ],
        },
    )


_ORIGINAL = (
    "A lightweight grid micro-framework supporting Alpha, Beta, Gamma, Delta, Epsilon etc. "
    "Major Sponsor: Gridworks from Example Projects."
)
_COPY = "A lightweight grid micro-framework supporting Alpha, Beta, Gamma, Delta, Epsilon"
_QUESTION = (
    "Which NuGet package is a lightweight grid micro-framework supporting Alpha, Beta, "
    "Gamma, Delta and Epsilon, and what website does NuGet list for it?"
)


def test_an_original_with_a_longer_description_beats_shorter_copies_of_it(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "azuresearch-usnc.nuget.org"
        return _nuget(
            ("Gridkit.Testable", _COPY),
            ("Gridkit.Net20", _COPY),
            ("Kit.Gridkit", _COPY),
            ("Gridkit", _ORIGINAL),
        )

    with _app(settings, handler) as api:
        report = _ask(api, _QUESTION)
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["Gridkit"]
    assert any("named after" in note for note in report.coverage.limitations)


def test_the_record_that_carries_more_of_the_request_wins(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _nuget(
            ("Gridlite", "A lightweight grid micro-framework supporting Alpha, Beta"),
            ("Gridkit", _ORIGINAL),
        )

    with _app(settings, handler) as api:
        report = _ask(api, _QUESTION)
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["Gridkit"]


def test_equal_unrelated_roots_are_candidates_with_the_original_among_them(
    settings: Settings,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _nuget(
            ("Gridkit.Testable", _COPY),
            ("Gridkit.Net20", _COPY),
            ("Cellforge", _COPY + " and Zeta"),
            ("Gridkit", _ORIGINAL),
        )

    with _app(settings, handler) as api:
        report = _ask(api, _QUESTION)
    assert report.status != "complete"
    assert {row.key for row in report.rows} == {"Cellforge", "Gridkit"}
    assert _cells(report) == {"candidate"}


def test_a_republished_name_may_carry_a_release_number() -> None:
    assert _derives("Net4x.Checkwise9.Library", "Checkwise")
    assert _derives("Checkwise2", "Checkwise")
    assert not _derives("Checkwiser", "Checkwise")
    assert not _derives("Checkwise9x", "Checkwise")


# --------------------------------------------------------------------------- wording


def test_an_indefinite_article_introduces_a_description_not_a_name() -> None:
    question = (
        "Which NuGet package is a validation library for .NET that builds typed rules? "
        "Give its package ID."
    )
    assert software_media._explicit_name(question) is None
    route = software_media.interpret(question)
    assert route is not None
    assert not any(c.options.get("query") == "validation" for c in route.calls)
    # A definite article still introduces the library the request names.
    assert software_media._explicit_name("What license does the requests library use?") == (
        "requests"
    )


def test_a_closing_bracket_inside_a_topic_is_kept() -> None:
    query = software_media._topical_query(
        "Find Packagist libraries for parsing time zone data (IANA)."
    )
    assert query == "parsing time zone data (IANA)"
    assert software_media._topical_query("Find Packagist libraries for dates (and times)") == (
        "dates (and times)"
    )
    assert software_media._topical_query("Find Packagist libraries for dates)") == "dates"


def test_composer_coordinate_format_is_not_a_github_repository():
    question = (
        "Which Packagist package describes itself as an HTTP client library? "
        "Give the vendor/name and license."
    )
    route = route_for(question)
    assert route and route.calls and route.calls[0].provider == "packagist"
    github = route_for("How many stars does github repository guzzle/guzzle have?")
    assert github and github.calls and github.calls[0].provider == "github"


def test_nuget_downloads_remain_numeric_and_unknown_is_not_zero(settings: Settings):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "azuresearch-usnc.nuget.org"
        response = _nuget(("Gridkit", "Grid library"), ("OtherToolkit", "Other grid"))
        body = response.json()
        body["data"][0]["totalDownloads"] = 1978
        return httpx.Response(200, json=body)

    call = {"provider": "nuget", "capability": "packages.search", "options": {"query": "grid"}}
    with _app(settings, handler) as client:
        data = client.post("/v1/records", json={"calls": [call]}).raise_for_status().json()
    first, other = data["sources"][0]["records"]
    assert first["facts"]["downloads"] == 1978
    assert "downloads" not in other["facts"]


def test_a_missing_download_total_cannot_prove_one_package_is_more_popular(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        response = _nuget(("Gridkit", _COPY), ("Cellforge", _COPY))
        body = response.json()
        body["data"][0]["totalDownloads"] = 1978
        return httpx.Response(200, json=body)

    with _app(settings, handler) as api:
        report = _ask(api, _QUESTION)
    assert report.status != "complete"
    assert {row.key for row in report.rows} == {"Gridkit", "Cellforge"}
    assert _cells(report) == {"candidate"}


def test_published_nuget_counts_can_distinguish_equally_described_projects(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        body = _nuget(("Gridkit", _COPY), ("Cellforge", _COPY)).json()
        body["data"][0]["totalDownloads"] = 1978
        body["data"][1]["totalDownloads"] = 61040
        return httpx.Response(200, json=body)

    with _app(settings, handler) as api:
        report = _ask(api, _QUESTION)
    assert report.status == "complete"
    assert [row.key for row in report.rows] == ["Cellforge"]
    assert any("same wording" in reason for reason in report.coverage.limitations)
