"""Task vocabulary and abstention tests over the real registry.

Discovery answers natural-language task descriptions, so two behaviours matter
beyond exact identifiers: a request phrased the way people actually talk about
a subject ("what does a product cost in the shop") must reach the sources that
serve it, and a request the collection cannot serve (a personal package
tracking number, a flight booking) must abstain instead of matching on the one
common word it happens to share.  The queries here are phrased differently
from the discovery baseline on purpose: they exercise the generalisable
vocabulary and abstention rules, not particular questions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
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


def _capabilities(registry: ProviderRegistry, task: str) -> list[str]:
    return [
        f"{match.provider}:{match.capability}"
        for match in registry.search_capabilities(task, limit=3)
    ]


@pytest.mark.parametrize(
    ("task", "expected"),
    (
        (
            "Who holds the largest bank deposits by branch in Montana?",
            "fdic-banks:deposits.branches",
        ),
        ("What was monthly unemployment in France last year?", "eurostat:unemployment.monthly"),
        (
            "Which Washington contractors have an electrical license and when does it expire?",
            "business-licenses:contractors.washington",
        ),
        (
            "Find licensed photos with attribution and a link to the original",
            "openverse:images.search",
        ),
        ("Compare hospitals in Oregon with at least 250 beds", "cms-hospitals:hospitals.search"),
        ("Look up recent Python package releases on PyPI", "feeds:pypi.releases"),
        ("Fetch metadata for a specific PyPI version", "pypi:releases.get"),
        ("track the version of our packages on PyPI", "pypi:releases.get"),
        ("track my package versions on PyPI", "pypi:releases.get"),
        ("where are my packages published on npm", "npmjs:packages.get"),
        ("track our orders of federal contracts", "usaspending:awards.search"),
        (
            "Get the latest published software release notes for a GitHub repository",
            "github:releases.latest",
        ),
        (
            "Find academic journal articles by topic with publication dates and citation counts",
            "crossref:articles.search",
        ),
        # Vocabulary: how people name the subject, not just the provider's words.
        ("find a band in the music database", "musicbrainz:artists.search"),
        ("search music tracks by an artist", "deezer:tracks.search"),
        ("get the creature details for a specific pokemon", "pokeapi:pokemon.get"),
        ("what do shopper price scans say a grocery product costs", "open-prices:prices.search"),
        ("find trade flows of exports between two countries", "comtrade:trade.preview"),
        (
            "how many views did a wikipedia article get last month",
            "wikimedia-pageviews:articles.pageviews",
        ),
        ("read the repository details from the code hosting site", "github:repos.get"),
        ("when does a python release stop getting security fixes", "endoflife:products.get"),
        ("find stream gauges within ten kilometers of a coordinate", "usgs-water:sites.nearby"),
        (
            "which aircraft are overhead at a downtown coordinate right now",
            "adsb-lol:aircraft.nearby",
        ),
        ("who is the MP for a scottish constituency", "uk-parliament:members.search"),
        ("find freely licensed recordings of songbirds", "openverse:audio.search"),
        ("find the library catalog work record for a classic novel", "openlibrary:books.search"),
        ("any severe thunderstorm warnings active right now", "nws:alerts.active"),
        ("which consumer products were recalled this year", "cpsc:recalls.search"),
        (
            "how much did homes in a residential area sell for",
            "uk-land-registry:house_prices.search",
        ),
        (
            "any proposed rules about pesticide use in the federal register",
            "federalregister:documents.search",
        ),
    ),
)
def test_task_vocabulary_reaches_the_serving_capability(
    registry: ProviderRegistry, task: str, expected: str
) -> None:
    assert expected in _capabilities(registry, task), task


@pytest.mark.parametrize(
    "task",
    (
        "where can I track my package with tracking number AB123456789CD",
        "where is the courier bringing our online order",
        "where on earth is the package I ordered last week",
        "track my packages",
        "where is my order from last week",
        "how much is my 2016 car worth if I sell it today",
        "what are the showtimes for a new movie at my local cinema",
        "how much is a round-trip flight from chicago to seattle next friday",
        "what is the traffic like on a ring road near a big city right now",
    ),
)
def test_personal_and_off_collection_requests_abstain(
    registry: ProviderRegistry, task: str
) -> None:
    """No public source serves these; matching on shared words would mislead."""
    assert registry.search_capabilities(task) == [], task
    assert registry.search(task) == [], task


def test_values_do_not_dilute_the_subject(registry: ProviderRegistry) -> None:
    """A year in the request is a value, not a topic the collection indexes."""
    assert "uk-land-registry:house_prices.search" in _capabilities(
        registry, "how much did homes sell for in 2024"
    )


def test_vocab_rules_are_deterministic(registry: ProviderRegistry) -> None:
    task = "what do shopper price scans say a grocery product costs"
    assert _capabilities(registry, task) == _capabilities(registry, task)


def test_page_views_and_article_popularity_are_different_tasks(registry: ProviderRegistry):
    assert _capabilities(registry, "Page views by Wikipedia article")[0] == (
        "wikimedia-pageviews:articles.pageviews"
    )
    assert _capabilities(registry, "Top viewed Wikipedia articles")[0] == (
        "wikimedia-pageviews:articles.top"
    )
