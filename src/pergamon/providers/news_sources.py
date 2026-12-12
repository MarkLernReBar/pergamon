"""Official public newsroom RSS/Atom feeds as headline search sources.

Each alias is a vetted official feed (government, central bank, standards,
health or multilateral institution newsroom). The adapter returns headlines,
publisher summaries, links and dates only; it never fetches or redistributes
article bodies. Feeds that require credentials, block automated access or lack
an official public RSS/Atom endpoint are excluded.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, primitive_id, text_value
from pergamon.primitives import Document
from pergamon.providers.base import SourceAdapter
from pergamon.providers.families import FeedAdapter

LICENSE = "Publisher copyright; headlines, short summaries and links only"
_SUMMARY_LIMIT = 512


class NewsFeed(BaseModel):
    alias: str
    url: str
    publisher: str
    focus: str


NEWS_FEEDS: tuple[NewsFeed, ...] = (
    NewsFeed(
        alias="justice",
        url="https://www.justice.gov/news/rss?type=press_release",
        publisher="U.S. Department of Justice",
        focus="US federal justice and enforcement news",
    ),
    NewsFeed(
        alias="sec",
        url="https://www.sec.gov/news/pressreleases.rss",
        publisher="U.S. Securities and Exchange Commission",
        focus="US securities market regulation press releases",
    ),
    NewsFeed(
        alias="cftc",
        url="https://www.cftc.gov/RSS/RSSGP/rssgp.xml",
        publisher="U.S. Commodity Futures Trading Commission",
        focus="US derivatives and futures market news",
    ),
    NewsFeed(
        alias="federalreserve",
        url="https://www.federalreserve.gov/feeds/press_all.xml",
        publisher="Federal Reserve Board",
        focus="US central bank press releases",
    ),
    NewsFeed(
        alias="ecb",
        url="https://www.ecb.europa.eu/rss/press.html",
        publisher="European Central Bank",
        focus="Euro area central bank press releases",
    ),
    NewsFeed(
        alias="boe",
        url="https://www.bankofengland.co.uk/rss/news",
        publisher="Bank of England",
        focus="UK central bank news",
    ),
    NewsFeed(
        alias="rba",
        url="https://www.rba.gov.au/rss/rss-cb-media-releases.xml",
        publisher="Reserve Bank of Australia",
        focus="Australian central bank media releases",
    ),
    NewsFeed(
        alias="nist",
        url="https://www.nist.gov/news-events/news/rss.xml",
        publisher="National Institute of Standards and Technology",
        focus="US measurement standards and technology news",
    ),
    NewsFeed(
        alias="nasa",
        url="https://www.nasa.gov/news-release/feed/",
        publisher="NASA",
        focus="US space agency news releases",
    ),
    NewsFeed(
        alias="energy",
        url="https://www.energy.gov/rss",
        publisher="U.S. Department of Energy",
        focus="US energy department articles",
    ),
    NewsFeed(
        alias="cdc",
        url="https://tools.cdc.gov/api/v2/resources/media/132608.rss",
        publisher="U.S. Centers for Disease Control and Prevention",
        focus="US public health news releases",
    ),
    NewsFeed(
        alias="who",
        url="https://www.who.int/rss-feeds/news-english.xml",
        publisher="World Health Organization",
        focus="Global health news",
    ),
    NewsFeed(
        alias="un-press",
        url="https://press.un.org/en/rss.xml",
        publisher="United Nations",
        focus="UN press releases",
    ),
    NewsFeed(
        alias="ca-gov",
        url="https://www.gov.ca.gov/feed/",
        publisher="California Governor's Office",
        focus="California state government news",
    ),
    NewsFeed(
        alias="utah-gov",
        url="https://governor.utah.gov/rss",
        publisher="Utah Governor's Office",
        focus="Utah state government news",
    ),
)
NEWS_FEED_INDEX = {feed.alias: feed for feed in NEWS_FEEDS}

NewsSource = Literal[
    "justice",
    "sec",
    "cftc",
    "federalreserve",
    "ecb",
    "boe",
    "rba",
    "nist",
    "nasa",
    "energy",
    "cdc",
    "who",
    "un-press",
    "ca-gov",
    "utah-gov",
]


class NewsSearchOptions(BaseModel, extra="forbid"):
    """Search one official newsroom feed for headline-level items."""

    source: NewsSource
    query: str | None = Field(default=None, min_length=1, max_length=200)
    limit: int = Field(default=10, ge=1, le=100)


class PublicNewsAdapter(SourceAdapter):
    provider_id = "public-news"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._parser = FeedAdapter(
            Settings.model_construct(feed_sites={feed.alias: feed.url for feed in NEWS_FEEDS}),
            http,
        )
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"news.search"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"source": sorted(NEWS_FEED_INDEX)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Public newsroom headlines",
            description=(
                "Search press releases from official newsroom feeds across justice, securities "
                "and derivatives markets, central banks, standards, space, "
                "energy, health, the UN and US state governors."
            ),
            homepage="https://www.rssboard.org/rss-specification",
            license=f"{LICENSE}; no article redistribution",
            attribution="Each item is attributed to its publishing newsroom",
            capabilities=(
                CapabilityDescriptor(
                    id="news.search",
                    summary=(
                        "Read one official newsroom feed and filter headlines by an "
                        "optional query. Useful terms: justice, securities, futures, "
                        "monetary policy, standards, space, energy, "
                        "public health, UN, state government."
                    ),
                    input_model=NewsSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "news.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await self._search(cast(NewsSearchOptions, options))

    async def _search(self, options: NewsSearchOptions) -> AdapterResult:
        feed = NEWS_FEED_INDEX[options.source]
        host = urlsplit(feed.url).hostname or ""
        result = await self._http.get(feed.url, allowed_hosts=(host,))
        ensure_success(result, provider=self.provider_id)
        entries = self._parser._parse(result.content, feed.alias)  # noqa: SLF001
        filtered = [entry for entry in entries if _matches(entry, options.query)]
        limited = filtered[: options.limit]
        items: list[dict[str, str]] = []
        for entry in limited:
            title = str(entry.get("title") or "Untitled")
            summary = text_value(entry.get("summary"))
            items.append(
                {
                    "id": text_value(entry.get("id")) or title,
                    "title": title,
                    "url": text_value(entry.get("url")) or "",
                    "published_at": text_value(entry.get("published_at")) or "",
                    "summary": summary[:_SUMMARY_LIMIT] if summary else "",
                    "author": text_value(entry.get("author")) or "",
                }
            )
        primitives = [self._document(feed.alias, item) for item in items]
        return AdapterResult(
            data={
                "source": feed.alias,
                "publisher": feed.publisher,
                "items": items,
                "count": len(items),
                "total_matches": len(filtered),
            },
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(filtered)),
            primitives=primitives,
            license=LICENSE,
            attribution=f"Headlines and links from {feed.publisher}",
        )

    @staticmethod
    def _document(alias: str, item: dict[str, str]) -> Document:
        return Document(
            id=primitive_id("public-news", alias, item["id"]),
            provider="public-news",
            title=item["title"],
            summary=item["summary"] or None,
            url=item["url"] or None,
            document_type="news_headline",
            authors=[item["author"]] if item["author"] else [],
            published_at=_published(item["published_at"]),
            attributes={"source": alias, "published_at": item["published_at"]},
        )


def _matches(entry: Mapping[str, JsonValue], query: str | None) -> bool:
    if not query:
        return True
    needle = query.lower()
    haystack = " ".join(
        text_value(entry.get(field)) or "" for field in ("title", "summary", "author")
    ).lower()
    return needle in haystack


def _published(value: str) -> datetime | None:
    """Parse RFC 2822 or ISO feed dates, returning ``None`` when unparseable."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return parse_datetime(value)
