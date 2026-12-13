"""Natural wording that asks for the adopted general project, not a narrow variant.

Three phrasings used to resolve to the wrong crate and report it complete:

* an explicit exclusion ("not a format-specific one") was not read as a request
  for the general project;
* "go-to", "default to" and "build on" were not read as adoption claims, so the
  record with the most overlapping description words beat the most adopted one;
* a split-out part of a project, which republishes the root's wording and is
  installed with it, outranked the root on download counts.

Registry records here are invented; no network is read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.packages import interpret


def _app(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> dict[str, Any]:
    return api.post("/v1/ask", json={"question": question, "fresh": True}).raise_for_status().json()


def _crates(*records: tuple[str, str, int]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "crates.io"
        return httpx.Response(
            200,
            json={
                "crates": [
                    {
                        "name": name,
                        "id": name,
                        "description": description,
                        "downloads": downloads,
                        "homepage": f"https://example.invalid/{name}",
                    }
                    for name, description, downloads in records
                ],
                "meta": {"total": len(records)},
            },
        )

    return handler


@pytest.mark.parametrize(
    "question, broad, standard",
    [
        (
            "I need to read and write many data formats from Rust and want the go-to crate, "
            "not a format-specific one.",
            True,
            True,
        ),
        (
            "Which Rust crate do most people default to for parsing flags and subcommands?",
            False,
            True,
        ),
        (
            "For async networking in Rust, which runtime do most async libraries build on "
            "rather than a niche one?",
            True,
            True,
        ),
        # Plain statements of a need carry neither claim.
        ("I need a Rust crate for parsing flags and subcommands.", False, False),
        (
            "I want to go to production with a Rust crate that reads many data formats.",
            False,
            False,
        ),
        # A narrow-variant word without an exclusion is not an exclusion.
        ("I need a Rust crate for a domain-specific language of data formats.", False, False),
    ],
)
def test_adoption_and_exclusion_wording(question: str, broad: bool, standard: bool) -> None:
    clue = interpret(question)
    assert clue is not None
    assert (clue.broad, clue.standard) == (broad, standard)


def test_an_excluded_narrow_variant_and_go_to_wording_select_the_general_project(
    settings: Settings,
) -> None:
    settings.enable_ask = True
    handler = _crates(
        ("tomlish", "A native encoder and decoder of TOML-formatted files", 900_000),
        ("lexwire", "A binary encoder and decoder implementation", 800_000),
        ("pivotal", "A generic serialization and deserialization framework", 500_000),
    )
    with _app(settings, handler) as api:
        result = _ask(
            api,
            "My Rust service must read and write a variety of data formats, and I'd like the "
            "standard go-to crate for this, not a format-specific one. What is it called?",
        )
    assert result["status"] == "complete"
    assert result["rows"][0]["key"] == "pivotal"


def test_a_project_others_build_on_beats_a_helper_with_more_matching_words(
    settings: Settings,
) -> None:
    settings.enable_ask = True
    handler = _crates(
        (
            "swiftlet",
            "Async runtime agnostic abstractions for asynchronous executors",
            100_000,
        ),
        ("driftwood", "An event-driven, non-blocking I/O platform for async programs", 700_000),
    )
    with _app(settings, handler) as api:
        result = _ask(
            api,
            "For async networking in Rust, I want the runtime most async libraries build on "
            "rather than a niche one. Which crate is it?",
        )
    assert result["status"] == "complete"
    assert result["rows"][0]["key"] == "driftwood"


def test_a_split_out_part_does_not_outrank_its_root(settings: Settings) -> None:
    settings.enable_ask = True
    summary = "A simple to use, efficient, and full-featured command line argument parser"
    handler = _crates(
        ("quillcli_builder", summary, 900_000),
        ("quillcli", summary, 800_000),
    )
    with _app(settings, handler) as api:
        result = _ask(
            api,
            "I'm building a Rust CLI tool that needs flags, options and subcommands. Which "
            "crate do most people default to for parsing them?",
        )
    assert result["status"] == "complete"
    assert result["rows"][0]["key"] == "quillcli"


def test_a_part_is_kept_when_its_root_is_not_a_candidate(settings: Settings) -> None:
    settings.enable_ask = True
    summary = "A simple to use, efficient, and full-featured command line argument parser"
    handler = _crates(
        ("quillcli_builder", summary, 900_000),
        ("argsweep", "Another command line argument parser", 100_000),
    )
    with _app(settings, handler) as api:
        result = _ask(
            api,
            "I'm building a Rust CLI tool that needs flags, options and subcommands. Which "
            "crate do most people default to for parsing them?",
        )
    assert result["rows"][0]["key"] == "quillcli_builder"


def test_equal_evidence_still_reports_ambiguity(settings: Settings) -> None:
    settings.enable_ask = True
    summary = "A command line argument parser"
    handler = _crates(("alphacli", summary, 500_000), ("betacli", summary, 500_000))
    with _app(settings, handler) as api:
        result = _ask(
            api,
            "Which Rust crate do most people default to for parsing flags and subcommands?",
        )
    assert result["status"] != "complete"
    assert not result["rows"]
