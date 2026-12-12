"""Routing for package metadata and public entertainment, bound to real sources.

Each executable expectation is validated against the installed registry, so a
provider or option rename fails here rather than at request time.  The cases
are ordinary paraphrases and ordinary non-software requests, not benchmark
lookups: a package, title or team named in a test exercises general extraction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.software_media import interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    gateway = HttpGateway(
        Settings(env="development"),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        yield ProviderRegistry(build_adapters(Settings(env="development"), gateway))
    finally:
        asyncio.run(gateway.close())


def _route(question: str) -> Route:
    route = interpret(question)
    assert isinstance(route, Route), question
    return route


def _validated(registry: ProviderRegistry, route: Route) -> Route:
    assert route.kind == "lookup"
    for item in (*route.calls, *route.alternatives):
        registry.validate(item)
    return route


EXECUTABLE = (
    # Package metadata across ecosystems, including names with punctuation.
    (
        "What license does the Python package requests use?",
        "pypi",
        "packages.get",
        {"project": "requests"},
    ),
    ("Show me the npm package `@types/node`.", "npmjs", "packages.get", {"package": "@types/node"}),
    (
        "What is the homepage of the Rust crate serde?",
        "crates",
        "crates.get",
        {"crate": "serde"},
    ),
    (
        "What is the purpose of the Ruby gem nokogiri?",
        "rubygems",
        "gems.search",
        {"query": "nokogiri"},
    ),
    (
        "Find the NuGet package Newtonsoft.Json and its license.",
        "nuget",
        "packages.search",
        {"query": "Newtonsoft.Json"},
    ),
    (
        "What's the homepage of .NET's Newtonsoft.Json package?",
        "nuget",
        "packages.search",
        {"query": "Newtonsoft.Json"},
    ),
    (
        "Look up the Maven artifact org.apache.commons:commons-lang3.",
        "maven",
        "artifacts.search",
        {"query": "org.apache.commons:commons-lang3"},
    ),
    (
        "What's the homepage of the `serde` Rust crate?",
        "crates",
        "crates.get",
        {"crate": "serde"},
    ),
    (
        "What license does the Python package scikit-learn use?",
        "pypi",
        "packages.get",
        {"project": "scikit-learn"},
    ),
    # TV shows, networks and release metadata.
    (
        "What network aired the TV show The Bear?",
        "tvmaze",
        "shows.search",
        {"query": "The Bear"},
    ),
    ("Which network is 'The Bear' on?", "tvmaze", "shows.search", {"query": "The Bear"}),
    (
        "When did the TV series Battlestar Galactica premiere?",
        "tvmaze",
        "shows.search",
        {"query": "Battlestar Galactica"},
    ),
    ("Which network aired Friends?", "tvmaze", "shows.search", {"query": "Friends"}),
    # Films, albums and songs.
    (
        "When was the 1982 film Blade Runner released?",
        "itunes",
        "media.search",
        {"query": "Blade Runner 1982", "media": "movie"},
    ),
    (
        "What year did the movie 2001: A Space Odyssey come out?",
        "itunes",
        "media.search",
        {"query": "2001: A Space Odyssey", "media": "movie"},
    ),
    ("When did the film Heat come out?", "itunes", "media.search", {"query": "Heat"}),
    (
        "What is the movie Cast Away about?",
        "itunes",
        "media.search",
        {"query": "Cast Away", "media": "movie"},
    ),
    (
        "Where is the band Radiohead from?",
        "musicbrainz",
        "artists.search",
        {"query": "Radiohead"},
    ),
    (
        "What is the band Radiohead's hometown?",
        "musicbrainz",
        "artists.search",
        {"query": "Radiohead"},
    ),
    (
        "Who sings the song 'Blinding Lights'?",
        "deezer",
        "tracks.search",
        {"query": "Blinding Lights"},
    ),
    (
        "When was the album Random Access Memories released?",
        "itunes",
        "media.search",
        {"query": "Random Access Memories", "media": "music"},
    ),
    ("When was the album '1989' released?", "itunes", "media.search", {"query": "1989"}),
    (
        "What album is 'Yesterday' on?",
        "itunes",
        "media.search",
        {"query": "Yesterday", "media": "music"},
    ),
    (
        "Which artist sings 'Blinding Lights'?",
        "deezer",
        "tracks.search",
        {"query": "Blinding Lights"},
    ),
    # Baseball, hockey and German football fixtures.
    ("Which MLB team plays in Boston?", "mlb-stats", "teams.search", {"query": "Boston"}),
    ("Which MLB team is based in Boston?", "mlb-stats", "teams.search", {"query": "Boston"}),
    ("What is the NHL team in Seattle?", "nhl", "teams.search", {"query": "Seattle"}),
    ("List the NHL teams.", "nhl", "teams.search", {}),
    (
        "Bundesliga matchday 5 fixtures in 2023",
        "openliga",
        "matches.matchday",
        {"league": "bl1", "season": 2023, "matchday": 5},
    ),
    (
        "2. Bundesliga 2024 matchday 10 results.",
        "openliga",
        "matches.matchday",
        {"league": "bl2", "season": 2024, "matchday": 10},
    ),
    (
        "3. Liga matchday 12 in 2024",
        "openliga",
        "matches.matchday",
        {"league": "bl3", "season": 2024, "matchday": 12},
    ),
    ("Bundesliga fixtures", "openliga", "matches.matchday", {"league": "bl1"}),
    (
        "Bundesliga 5. Spieltag 2024",
        "openliga",
        "matches.matchday",
        {"league": "bl1", "season": 2024, "matchday": 5},
    ),
    # Topic discovery where the registry really supports it.
    (
        "Which 5 npm packages help with CSV parsing?",
        "npmjs",
        "packages.search",
        {"query": "CSV parsing", "limit": 5},
    ),
    (
        "Find 3 Rust crates for JSON serialization.",
        "crates",
        "crates.search",
        {"query": "JSON serialization", "limit": 3},
    ),
    (
        "Which 12 Ruby gems handle payments?",
        "rubygems",
        "gems.search",
        {"query": "payments"},
    ),
)


@pytest.mark.parametrize(("question", "provider", "capability", "options"), EXECUTABLE)
def test_routes_resolve_to_the_registered_operation(
    registry: ProviderRegistry,
    question: str,
    provider: str,
    capability: str,
    options: dict[str, object],
) -> None:
    route = _validated(registry, _route(question))
    first = route.calls[0]
    assert (first.provider, first.capability) == (provider, capability)
    assert {name: first.options[name] for name in options} == options


def test_song_answer_keeps_an_equivalent_fallback(registry: ProviderRegistry) -> None:
    route = _validated(registry, _route("Who recorded the song 'Yesterday'?"))
    assert route.calls[0].provider == "deezer"
    assert [(c.provider, c.capability) for c in route.alternatives] == [("itunes", "media.search")]
    assert route.subject == "Yesterday" and route.unique


def test_counts_rank_names_and_disambiguation(registry: ProviderRegistry) -> None:
    route = _validated(registry, _route("Show me 5 npm packages for parsing CSV."))
    assert route.limit == 5 and route.calls[0].options["limit"] == 5
    assert route.subject is None and not route.unique

    show = _validated(registry, _route("What network aired the TV show The Bear?"))
    assert show.subject == "The Bear" and show.unique

    team = _validated(registry, _route("Which MLB team plays in Boston?"))
    assert team.subject == "Boston" and not team.unique

    directory = _validated(registry, _route("List 10 MLB teams."))
    assert directory.limit == 10


def test_matchday_and_season_numbers_are_not_result_counts(registry: ProviderRegistry) -> None:
    for question in (
        "Bundesliga matchday 12 in 2024 scores",
        "Bundesliga 2023-24 matchday 7 results",
        "2. Bundesliga 2024 matchday 10 results.",
    ):
        route = _validated(registry, _route(question))
        assert route.limit is None, question
        assert route.calls[0].options.get("matchday") in (7, 10, 12)


def test_package_example_does_not_shadow_a_media_title(registry: ProviderRegistry) -> None:
    route = _validated(registry, _route("When was the movie The Package released?"))
    assert route.calls[0].provider == "itunes"
    assert route.calls[0].options["media"] == "movie"


def test_missing_input_is_a_specific_clarification() -> None:
    package = _route("What is the license of the package?")
    assert package.clarify and "package" in package.clarify.lower()
    assert not package.calls

    season = _route("Bundesliga 2024 fixtures")
    assert season.clarify and "matchday" in season.clarify

    year = _route("Bundesliga matchday 7 fixtures")
    assert year.clarify and "season" in year.clarify

    artist = _route("What genre is the music artist?")
    assert artist.clarify and "artist" in artist.clarify


@pytest.mark.parametrize(
    "question",
    (
        "Premier League fixtures this weekend",
        "What is the cast of the TV show The Bear?",
        "Who starred in the movie Heat?",
        "Who are the members of the band Radiohead?",
        "Who is the lead singer of Radiohead?",
        "What movies did Christopher Nolan direct?",
        "How many albums does Radiohead have?",
        "Which MLB team does Shohei Ohtani play for?",
        "What are the best Python libraries for parsing XML?",
    ),
)
def test_genuinely_unsupported_parts_abstain(question: str) -> None:
    route = _route(question)
    assert route.unsupported and not route.calls and not route.clarify


@pytest.mark.parametrize(
    "question",
    (
        "What is the license for a food truck in Chicago?",
        "What is the license plate number for the car?",
        "What are the opening hours of the library?",
        "Track my package from Amazon.",
        "What is the CVE in the npm package lodash?",
        "Find academic papers about the Rust programming language.",
        "Find a paper about npm package managers.",
        "Who is the artist who painted the Mona Lisa?",
        "What is the purpose of the library book?",
        "How do I get a job as a Python developer?",
        "What is the postal code for the branch?",
        "What is the routing number for my bank branch?",
        "What is the capital of France?",
        "What is the band gap of silicon?",
        "The rubber band industry employs many people.",
    ),
)
def test_unrelated_requests_are_not_intercepted(question: str) -> None:
    assert interpret(question) is None


def test_route_outcome_is_exactly_one_of_calls_or_messages() -> None:
    for question in (
        "What license does the Python package requests use?",
        "What is the license of the package?",
        "Premier League fixtures this weekend",
    ):
        route = _route(question)
        assert sum(bool(v) for v in (route.calls, route.clarify, route.unsupported)) == 1
