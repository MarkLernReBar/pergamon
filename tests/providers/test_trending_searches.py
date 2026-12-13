from __future__ import annotations

import asyncio

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Observation
from pergamon.providers.trending_searches import TrendingSearchesAdapter

ITEMS = """
<item>
  <title>ban vs sa</title>
  <ht:approx_traffic>500+</ht:approx_traffic>
  <description/>
  <link>https://trends.google.com/trending/rss?geo=US</link>
  <pubDate>Sun, 13 Dec 2026 08:40:00 -0800</pubDate>
  <ht:picture>https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcTNhtF3fU4J</ht:picture>
  <ht:picture_source>Rediff.com</ht:picture_source>
  <ht:news_item>
    <ht:news_item_title>Ferreira hits 49-ball century</ht:news_item_title>
    <ht:news_item_url>https://www.rediff.com/cricket/report/example.htm</ht:news_item_url>
    <ht:news_item_source>Rediff.com</ht:news_item_source>
  </ht:news_item>
</item>
<item>
  <title>Bayern Munich</title>
  <ht:approx_traffic>2000+</ht:approx_traffic>
  <description/>
  <link>https://trends.google.com/trending/rss?geo=US</link>
  <pubDate>Sun, 13 Dec 2026 08:30:00 -0800</pubDate>
</item>
<item>
  <title>bundesliga</title>
  <ht:approx_traffic>1000+</ht:approx_traffic>
  <description/>
  <link>https://trends.google.com/trending/rss?geo=US</link>
  <pubDate>Sun, 13 Dec 2026 08:20:00 -0800</pubDate>
</item>
"""


def feed(items: str = ITEMS, link: str = "https://trends.google.com/trending/rss?geo=US") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<rss xmlns:atom="http://www.w3.org/2005/Atom"
     xmlns:ht="https://trends.google.com/trending/rss" version="2.0">
<channel>
  <title>Daily Search Trends</title>
  <description>Recent searches</description>
  <link>{link}</link>
  <atom:link href="{link}" rel="self" type="application/rss+xml"/>
  {items}
</channel>
</rss>"""


async def _run(settings, handler, options):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(TrendingSearchesAdapter(http), "searches.trending", options)
    finally:
        await http.close()


def _serve(body: str, seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/xml"})

    return handler


async def test_geo_is_normalised_sent_and_records_keep_date_range_and_threshold(settings) -> None:
    seen: list[httpx.Request] = []
    result = await _run(settings, _serve(feed(), seen), {"geo": "us"})

    assert len(seen) == 1
    assert seen[0].url.host == "trends.google.com" and seen[0].url.path == "/trending/rss"
    assert dict(seen[0].url.params) == {"geo": "US"}
    assert result.source_urls == ["https://trends.google.com/trending/rss?geo=US"]
    assert result.data["feed_items"] == 3 and result.data["matched"] == 3
    assert result.data["feed_published_from"] == "2026-12-13T16:20:00+00:00"
    assert result.data["feed_published_to"] == "2026-12-13T16:40:00+00:00"
    first = result.data["records"][0]
    assert first == {
        "query": "ban vs sa",
        "geo": "US",
        "display_range": "500+",
        "traffic_at_least": 500,
        "published_at": "2026-12-13T16:40:00+00:00",
        "feed_position": 1,
    }
    obs = result.primitives[0]
    assert isinstance(obs, Observation)
    assert obs.value == 500 and obs.metric == "trending_search_traffic_lower_bound"
    assert obs.dimensions["comparison"] == "at_least" and obs.dimensions["geo"] == "US"
    assert obs.dimensions["display_range"] == "500+"
    assert obs.observed_at is not None and obs.published_at == obs.observed_at
    assert obs.identifiers == {"geo": "US"}
    assert "not an exact count" in (obs.summary or "")
    assert result.license and "redistribut" in result.license
    assert "policies.google.com/terms" in (result.attribution or "")
    assert "News articles" in result.data["scope"] and "no stated duration" in result.data["scope"]
    assert len({p.id for p in result.primitives}) == 3


async def test_news_and_images_are_not_returned(settings) -> None:
    result = await _run(settings, _serve(feed()), {"geo": "US"})
    blob = result.model_dump_json()
    for leaked in ("Ferreira", "rediff.com", "gstatic.com", "news_item"):
        assert leaked not in blob


async def test_term_filter_is_case_insensitive_and_keeps_feed_position(settings) -> None:
    result = await _run(settings, _serve(feed()), {"geo": "US", "query": "BAYERN"})
    assert result.data["matched"] == 1 and result.data["feed_items"] == 3
    assert result.data["term"] == "BAYERN"
    record = result.data["records"][0]
    assert record["query"] == "Bayern Munich" and record["feed_position"] == 2
    assert record["traffic_at_least"] == 2000
    assert result.page is not None and result.page.total == 1


async def test_no_match_is_empty_but_not_zero_audience(settings) -> None:
    result = await _run(settings, _serve(feed()), {"geo": "US", "query": "no such topic"})
    assert result.data["records"] == [] and result.primitives == []
    assert result.data["matched"] == 0 and result.data["feed_items"] == 3
    assert "says nothing about audience" in result.data["note"]


async def test_limit_truncates_and_reports_it(settings) -> None:
    result = await _run(settings, _serve(feed()), {"geo": "US", "limit": 2})
    assert result.data["returned"] == 2 and result.data["matched"] == 3
    assert result.data["truncated"] is True and len(result.primitives) == 2


async def test_identity_is_stable_across_fetches_and_distinct_per_market(settings) -> None:
    one = await _run(settings, _serve(feed()), {"geo": "US"})
    two = await _run(settings, _serve(feed()), {"geo": "us"})
    assert [p.id for p in one.primitives] == [p.id for p in two.primitives]
    gb = feed(link="https://trends.google.com/trending/rss?geo=GB")
    other = await _run(settings, _serve(gb), {"geo": "GB"})
    assert {p.id for p in other.primitives}.isdisjoint({p.id for p in one.primitives})


async def test_thousands_and_millions_buckets(settings) -> None:
    items = ITEMS.replace("500+", "20K+").replace("2000+", "2M+")
    result = await _run(settings, _serve(feed(items)), {"geo": "US"})
    assert [r["traffic_at_least"] for r in result.data["records"]] == [20_000, 2_000_000, 1000]


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"geo": "USA"},
        {"geo": "U1"},
        {"geo": "US", "query": ""},
        {"geo": "US", "query": "x" * 101},
        {"geo": "US", "limit": 0},
        {"geo": "US", "limit": 101},
        {"geo": "US", "url": "https://example.com/feed"},
    ],
)
def test_invalid_options_are_rejected(options) -> None:
    http = HttpGateway.__new__(HttpGateway)
    model = TrendingSearchesAdapter(http).capability("searches.trending").input_model
    with pytest.raises(ValidationError):
        model.model_validate(options)


async def test_feed_for_another_market_is_never_accepted(settings) -> None:
    other = feed(link="https://trends.google.com/trending/rss?geo=GB")
    with pytest.raises(UpstreamError, match="does not confirm the US market"):
        await _run(settings, _serve(other), {"geo": "US"})


@pytest.mark.parametrize(
    "link",
    [
        "https://trends.google.com/trending/rss",
        "https://trends.google.com/trending/rss?geo=US&amp;geo=GB",
        "https://trends.google.com/explore?geo=US",
        "https://example.com/trending/rss?geo=US",
    ],
)
async def test_unconfirmed_echo_is_rejected(settings, link) -> None:
    with pytest.raises(UpstreamError, match="does not confirm"):
        await _run(settings, _serve(feed(link=link)), {"geo": "US"})


async def test_mismatched_self_link_is_rejected(settings) -> None:
    body = feed().replace('href="https://trends.google.com/trending/rss?geo=US"', 'href="x"')
    with pytest.raises(UpstreamError, match="does not confirm"):
        await _run(settings, _serve(body), {"geo": "US"})


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("<rss><channel>", "malformed feed"),
        ("not xml", "malformed feed"),
        ("<feed/>", "without a channel"),
        (feed(items=""), "no trending searches"),
        (feed(ITEMS.replace("500+", "many")), "item 1 is malformed"),
        (feed(ITEMS.replace("<ht:approx_traffic>500+</ht:approx_traffic>", "")), "item 1"),
        (feed(ITEMS.replace("0+", "0")), "item 1"),
        (feed(ITEMS.replace("Sun, 13 Dec 2026 08:40:00 -0800", "yesterday")), "item 1"),
        (feed(ITEMS.replace("<title>ban vs sa</title>", "<title> </title>")), "item 1"),
    ],
)
async def test_malformed_feed_is_an_error_never_success(settings, body, message) -> None:
    with pytest.raises(UpstreamError, match=message):
        await _run(settings, _serve(body), {"geo": "US"})


async def test_entity_expansion_is_refused(settings) -> None:
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
        "<rss><channel><title>&b;</title></channel></rss>"
    )
    with pytest.raises(UpstreamError, match="malformed feed"):
        await _run(settings, _serve(bomb), {"geo": "US"})


async def test_upstream_error_status_is_raised(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found")

    with pytest.raises(UpstreamError):
        await _run(settings, handler, {"geo": "ZZ"})


async def test_rate_limit_surfaces_as_error(settings, monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    now = loop.time()
    attempts = 0
    waits: list[float] = []

    async def record_delay(seconds: float) -> None:
        nonlocal now
        now += seconds
        waits.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "30"})

    monkeypatch.setattr(loop, "time", lambda: now)
    monkeypatch.setattr("pergamon.http.asyncio.sleep", record_delay)
    with pytest.raises(UpstreamError):
        await _run(settings, handler, {"geo": "US"})
    assert attempts == 4 and len(waits) == 3 and all(seconds >= 30 for seconds in waits)
