"""A described project is never looked up by a word of its own description.

Offline checks of how a request that quotes or paraphrases a project's published
description is read: the verb after "which project" is not a name, a quoted
description stays one phrase, and a registry that cannot search descriptions asks
for the name instead of drifting to another domain.
"""

from __future__ import annotations

import pytest

from pergamon import intent, packages
from pergamon.intents import software_media


def _calls(question: str) -> list[tuple[str, str, dict[str, object]]]:
    route = intent.interpret(question)
    assert route is not None
    return [(c.provider, c.capability, dict(c.options)) for c in route.calls]


@pytest.mark.parametrize(
    "question",
    [
        "Which PyPI project sorts import statements automatically and what license does it use?",
        "Which PyPI package validates email addresses and what license does it use?",
        "What PyPI project converts Markdown into slides?",
    ],
)
def test_description_verb_is_not_a_pypi_project_name(question: str) -> None:
    assert software_media._explicit_name(question) is None
    route = intent.interpret(question)
    assert route is not None and not route.calls
    assert route.clarify == "Which PyPI project name should I look up?"


@pytest.mark.parametrize(
    ("question", "project"),
    [
        ("What does PyPI list for the weasyprint project?", "weasyprint"),
        ("What is the license of the PyPI project black?", "black"),
        ("What license does the PyPI project requests declare?", "requests"),
        ("Which license applies to the pypi package attrs?", "attrs"),
    ],
)
def test_named_pypi_project_is_still_read_exactly(question: str, project: str) -> None:
    assert _calls(question) == [("pypi", "packages.get", {"project": project})]


def test_quoted_description_on_pypi_asks_for_the_name() -> None:
    question = (
        'Which PyPI project describes itself as "Tiny, friendly diff tool" '
        "and what license expression does it declare?"
    )
    route = intent.interpret(question)
    assert route is not None and not route.calls
    assert route.clarify == "Which PyPI project name should I look up?"


def test_double_quoted_span_keeps_its_punctuation() -> None:
    text = 'calls itself "A neat\' parser, quick" and \'tomli\' and “curly, quote”'
    assert packages._quoted(text) == ["A neat' parser, quick", "tomli", "curly, quote"]


def test_quoted_description_is_one_clause() -> None:
    question = (
        'Which Rust crate describes itself as "A tiny, fast, zero-copy parser"? '
        "What is its license?"
    )
    subject = packages._subject(question)
    assert subject is not None
    assert [token.casefold() for token in subject.clauses[0]] == [
        "tiny",
        "fast",
        "zero-copy",
        "parser",
    ]
    assert ("crates", "crates.search", {"query": "tiny fast zero-copy parser", "limit": 20}) in (
        _calls(question)
    )


def test_billed_as_is_wording_not_a_name_or_a_search_term() -> None:
    question = (
        "What is the homepage of the NuGet package billed as a tiny, strict "
        "cron expression evaluator for .NET?"
    )
    assert software_media._explicit_name(question) is None
    queries = [options["query"] for _, _, options in _calls(question)]
    assert queries and not any("billed" in str(query) for query in queries)
