"""Market-specific trending searches from Google's officially offered public RSS export."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import stable_id
from pergamon.primitives import Observation
from pergamon.providers.base import SourceAdapter

_HOST = "trends.google.com"
_PATH = "/trending/rss"
_FEED_URL = f"https://{_HOST}{_PATH}"
_HT = "{https://trends.google.com/trending/rss}"
_ATOM = "{http://www.w3.org/2005/Atom}"
_HELP_URL = "https://support.google.com/trends/answer/3076011"
_TERMS_URL = "https://policies.google.com/terms"
_METRIC = "trending_search_traffic_lower_bound"
_UNIT = "searches (estimated lower bound of a traffic bucket)"
_LICENSE = (
    "Google Trends data from the public RSS export that Google documents at "
    f"{_HELP_URL}. Use is governed by the Google Terms of Service ({_TERMS_URL}). "
    "Google does not guarantee that the data may be redistributed."
)
_ATTRIBUTION = f"Source: Google Trends, trends.google.com. Terms: {_TERMS_URL}"
_SCOPE = (
    "Partial scope: only searches Google lists as trending now in this market, each with an "
    "estimated traffic bucket shown as a lower bound such as '500+'. It is not an exact "
    "count, not total search volume and carries no stated duration. News articles and images "
    "in the feed are not read or returned."
)
_EMPTY_NOTE = (
    "No trending search matched the term. That says nothing about audience size: the feed "
    "lists only what is trending now, so an unlisted topic can still have many searches."
)
_MULTIPLIERS = {"": 1, "K": 1_000, "M": 1_000_000}
_BUCKET = re.compile(r"(?P<digits>[0-9]{1,9})(?P<suffix>[KM]?)\+")


class TrendingSearchesOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    geo: str = Field(
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter country code of the market, e.g. US, GB, DE.",
    )
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Optional case-insensitive term; keeps trending searches containing it.",
    )
    limit: int = Field(default=25, ge=1, le=100)

    @field_validator("geo")
    @classmethod
    def _upper_geo(cls, value: str) -> str:
        return value.upper()


class _Item(BaseModel):
    query: str = Field(min_length=1)
    display_range: str
    threshold: int = Field(ge=1)
    published_at: datetime
    position: int = Field(ge=1)


def _text(parent: Element, tag: str) -> str | None:
    node = parent.find(tag)
    if node is None or node.text is None:
        return None
    value = node.text.strip()
    return value or None


def _echoed_geo(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != _HOST or parts.path != _PATH:
        return None
    values = parse_qs(parts.query).get("geo", [])
    return values[0].upper() if len(values) == 1 else None


def _threshold(display: str) -> int:
    match = _BUCKET.fullmatch(display)
    if match is None:
        raise ValueError("unreadable traffic bucket")
    return int(match["digits"]) * _MULTIPLIERS[match["suffix"]]


def _parse_feed(content: bytes, geo: str) -> list[_Item]:
    try:
        root = SafeElementTree.fromstring(content)
    except (ParseError, ValueError, DefusedXmlException) as exc:
        raise UpstreamError("Google Trends returned a malformed feed") from exc
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise UpstreamError("Google Trends returned a feed without a channel")
    self_link = channel.find(f"{_ATOM}link[@rel='self']")
    echoed = {
        _echoed_geo(_text(channel, "link")),
        _echoed_geo(self_link.get("href") if self_link is not None else None),
    }
    if echoed != {geo}:
        raise UpstreamError(f"Google Trends feed does not confirm the {geo} market")
    items: list[_Item] = []
    for position, node in enumerate(channel.findall("item"), start=1):
        display = _text(node, f"{_HT}approx_traffic")
        raw_date = _text(node, "pubDate")
        try:
            if display is None or raw_date is None:
                raise ValueError("incomplete item")
            published = parsedate_to_datetime(raw_date)
            if published.tzinfo is None:
                raise ValueError("undated timezone")
            items.append(
                _Item(
                    query=_text(node, "title") or "",
                    display_range=display,
                    threshold=_threshold(display),
                    published_at=published.astimezone(UTC),
                    position=position,
                )
            )
        except (ValueError, TypeError, ValidationError) as exc:
            raise UpstreamError(f"Google Trends feed item {position} is malformed") from exc
    if not items:
        raise UpstreamError("Google Trends feed contained no trending searches")
    return items


class TrendingSearchesAdapter(SourceAdapter):
    provider_id = "google-trends-rss"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Google Trends trending searches (RSS)",
            description=(
                "Google Trends lists popular searches in a country in its public RSS feed. "
                "Each result keeps the term, publication time and lower bound of the "
                "estimated search count."
            ),
            homepage=_HELP_URL,
            license=_LICENSE,
            attribution=_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="searches.trending",
                    summary=(
                        "Current trending searches by market with estimated search count ranges. "
                        "Only terms in the current feed are available."
                    ),
                    input_model=TrendingSearchesOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"searches.trending"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "searches.trending" or not isinstance(options, TrendingSearchesOptions):
            raise UpstreamError(f"Unsupported Google Trends request: {capability_id}")
        geo = options.geo
        result = await self._http.get(
            _FEED_URL,
            allowed_hosts=(_HOST,),
            params={"geo": geo},
            headers={"Accept": "application/rss+xml, application/xml;q=0.9"},
        )
        ensure_success(result, provider=self.provider_id)
        items = _parse_feed(result.content, geo)
        term = options.query.casefold() if options.query else None
        matched = [item for item in items if term is None or term in item.query.casefold()]
        shown = matched[: options.limit]
        observations = [
            Observation(
                provider=self.provider_id,
                id=stable_id(
                    self.provider_id, [geo, item.query.casefold(), item.published_at.isoformat()]
                ),
                title=f"{item.query} — trending in {geo}",
                summary=(
                    f"Trending search in {geo} with an estimated {item.display_range} searches "
                    "(lower-bound bucket, not an exact count)."
                ),
                url=result.url,
                identifiers={"geo": geo},
                labels=["trending-search", geo],
                published_at=item.published_at,
                metric=_METRIC,
                value=item.threshold,
                unit=_UNIT,
                observed_at=item.published_at,
                dimensions={
                    "geo": geo,
                    "query": item.query,
                    "display_range": item.display_range,
                    "comparison": "at_least",
                    "feed_position": item.position,
                },
            )
            for item in shown
        ]
        published = sorted(item.published_at for item in items)
        records: list[JsonValue] = [
            {
                "query": item.query,
                "geo": geo,
                "display_range": item.display_range,
                "traffic_at_least": item.threshold,
                "published_at": item.published_at.isoformat(),
                "feed_position": item.position,
            }
            for item in shown
        ]
        return AdapterResult(
            data={
                "geo": geo,
                "term": options.query,
                "feed_items": len(items),
                "matched": len(matched),
                "returned": len(records),
                "truncated": len(matched) > len(shown),
                "feed_published_from": published[0].isoformat(),
                "feed_published_to": published[-1].isoformat(),
                "records": records,
                "scope": _SCOPE,
                "terms_url": _TERMS_URL,
                "note": _EMPTY_NOTE if not matched else None,
            },
            primitives=list(observations),
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(total=len(matched)),
            license=_LICENSE,
            attribution=_ATTRIBUTION,
            cache_ttl_seconds=900,
        )
