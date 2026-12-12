"""Verify that current snapshots survive question planning without dropping filters."""

from __future__ import annotations

import os
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.questions import Report


def _ask(client: TestClient, text: str, **kwargs) -> Report:
    result = client.post("/v1/ask", json={"question": text, **kwargs})
    result.raise_for_status()
    return Report.model_validate_json(result.content)


@pytest.mark.parametrize(
    ("question", "provider"),
    [
        ("Show the current global cryptocurrency market capitalization", "coinpaprika"),
        ("What is Bitcoin dominance right now?", "coinpaprika"),
        ("List the top stories on Hacker News", "hackernews"),
        ("What's on the Hacker News front page today?", "hackernews"),
    ],
)
def test_current_feeds_can_be_previewed(settings, question, provider):
    with TestClient(create_app(settings.model_copy(update={"enable_ask": True}))) as client:
        result = _ask(client, question, preview=True)
    assert result.status == "preview" and not result.sources
    assert [c.provider for c in result.calls] == [provider]
    assert result.coverage.possible_providers == [provider]


@pytest.mark.parametrize(
    "question",
    [
        "Hacker News front page on May 10, 2024",
        "Which Hacker News top stories mention Go?",
        "Who wrote the top story on Hacker News?",
        "What will bitcoin dominance be next year?",
        "Give me the market cap of bitcoin",
        "Show the global crypto market cap in euros",
        "Is bitcoin dominance rising?",
    ],
)
def test_dont_substitute_an_unfiltered_feed(settings, question):
    with TestClient(create_app(settings.model_copy(update={"enable_ask": True}))) as client:
        result = _ask(client, question, preview=True)
    assert not any(c.provider in {"coinpaprika", "hackernews"} for c in result.calls)


def test_incomplete_market_snapshot_keeps_only_requested_values(settings):
    def response(req):
        assert req.url.path == "/v1/global"
        return httpx.Response(200, json={"market_cap_usd": 15000, "volume_24h_usd": 1700})

    app = create_app(
        settings.model_copy(update={"enable_ask": True}),
        http_transport=httpx.MockTransport(response),
        resolve_dns=False,
    )
    with TestClient(app) as client:
        result = _ask(client, "Current crypto market cap and BTC dominance")
    assert result.status == "partial"
    assert [row.fields["metric"].value for row in result.rows] == ["market_cap"]
    assert "bitcoin_dominance" in " ".join(result.coverage.limitations)


def test_select_before_applying_row_limit(settings):
    def response(req):
        return httpx.Response(
            200, json={"market_cap_usd": 15000, "bitcoin_dominance_percentage": 47.2}
        )

    app = create_app(
        settings.model_copy(update={"enable_ask": True}),
        http_transport=httpx.MockTransport(response),
        resolve_dns=False,
    )
    with TestClient(app) as client:
        result = _ask(client, "Current bitcoin dominance and global crypto market cap", limit=1)
        only = _ask(client, "What is the current Bitcoin dominance?", limit=1)
    assert result.status == "partial" and only.status == "complete"
    for report in (result, only):
        assert [r.fields["metric"].value for r in report.rows] == ["bitcoin_dominance"]
        assert Decimal(str(report.rows[0].fields["value"].value)) == Decimal("47.2")


@pytest.mark.skipif(os.getenv("PERGAMON_LIVE_FEEDS") != "1", reason="reads two public publishers")
def test_current_feeds_against_their_published_values():
    with TestClient(create_app(Settings(enable_ask=True, redis_url=None))) as client:
        crypto = _ask(client, "What is the total crypto market cap and bitcoin dominance today?")
        assert crypto.status == "complete"
        metrics = {r.fields["metric"].value: r.fields for r in crypto.rows}
        assert set(metrics) == {"market_cap", "bitcoin_dominance"}
        assert metrics["market_cap"]["unit"].value == "USD"
        assert Decimal(str(metrics["market_cap"]["value"].value)) > 0
        assert metrics["bitcoin_dominance"]["unit"].value == "%"
        assert 0 < Decimal(str(metrics["bitcoin_dominance"]["value"].value)) <= 100
        assert crypto.sources[0].provenance.source_urls == ["https://api.coinpaprika.com/v1/global"]
        feed = _ask(client, "What's currently on the Hacker News front page?", limit=3)
        assert feed.status == "complete" and len(feed.rows) == 3
        urls = feed.sources[0].provenance.source_urls
        assert urls[0] == "https://hacker-news.firebaseio.com/v0/topstories.json"
        assert len(urls) == 4
        for row, url in zip(feed.rows, urls[1:], strict=True):
            story_id = row.fields["id"].value.split(":")[-1]
            assert url == f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json"
            record = httpx.get(url, timeout=15)
            record.raise_for_status()
            assert record.json()["title"] == row.fields["title"].value
