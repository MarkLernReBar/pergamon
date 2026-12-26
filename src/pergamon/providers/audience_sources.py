"""Audience and media analytics: pageviews, news coverage, social trends, AI models."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    text_value,
)
from pergamon.primitives import Entity, Observation, Primitive, Publication
from pergamon.providers.base import EmptyOptions, SourceAdapter
from pergamon.providers.utils import as_object, unread_note

WIKIMEDIA_HOSTS = ("wikimedia.org",)
GDELT_HOSTS = ("api.gdeltproject.org",)
MASTODON_HOSTS = ("mastodon.social",)
LEMMY_HOSTS = ("lemmy.world",)
LOBSTERS_HOSTS = ("lobste.rs",)
OPENROUTER_HOSTS = ("openrouter.ai",)


def _ymd_day(value: str) -> datetime:
    return datetime.strptime(value[:8], "%Y%m%d").replace(tzinfo=UTC)


def _seen_date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _unique(records: list[dict[str, JsonValue]], key: str) -> list[dict[str, JsonValue]]:
    seen: set[str] = set()
    unique: list[dict[str, JsonValue]] = []
    for record in records:
        marker = str(record.get(key) or id(record))
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(record)
    return unique


class PageviewsOptions(BaseModel, extra="forbid"):
    article: str = Field(min_length=1, max_length=200, pattern=r"^[^/]+$")
    project: str | None = Field(default=None, pattern=r"^[a-z-]+\.wikipedia\.org$")
    access: Literal["all-access", "desktop", "mobile-web", "mobile-app"] = "all-access"
    start: str | None = Field(default=None, pattern=r"^\d{8}$")
    end: str | None = Field(default=None, pattern=r"^\d{8}$")
    days: int = Field(default=30, ge=1, le=90)

    @model_validator(mode="after")
    def _paired_dates(self) -> PageviewsOptions:
        if (self.start is None) != (self.end is None):
            raise ValueError("start and end must be provided together")
        return self

    def window(self) -> tuple[str, str]:
        if self.start and self.end:
            return self.start, self.end
        last_full_day = datetime.now(tz=UTC).date() - timedelta(days=1)
        end = last_full_day.strftime("%Y%m%d")
        start = (last_full_day - timedelta(days=self.days - 1)).strftime("%Y%m%d")
        return start, end


class TopArticlesOptions(BaseModel, extra="forbid"):
    date: str = Field(pattern=r"^\d{8}$")
    project: str | None = Field(default=None, pattern=r"^[a-z-]+\.wikipedia(\.org)?$")
    access: Literal["all-access", "desktop", "mobile-web", "mobile-app"] = "all-access"

    def top_project(self) -> str:
        project = self.project or "en.wikipedia.org"
        return project.removesuffix(".org")


class GdeltSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=250)
    limit: int = Field(default=25, ge=1, le=250)
    start: str | None = Field(default=None, pattern=r"^\d{14}$")
    end: str | None = Field(default=None, pattern=r"^\d{14}$")

    @model_validator(mode="after")
    def _paired_dates(self) -> GdeltSearchOptions:
        if (self.start is None) != (self.end is None):
            raise ValueError("start and end must be provided together")
        return self


class GdeltVolumeOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=250)
    timespan: str = Field(default="1week", pattern=r"^[0-9]+(min|hour|day|week|month)$")


class TrendsTagsOptions(BaseModel, extra="forbid"):
    limit: int = Field(default=10, ge=1, le=20)


class LobstersListOptions(BaseModel, extra="forbid"):
    page: int = Field(default=1, ge=1, le=10)


class LemmySearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=10, ge=1, le=50)
    sort: Literal["TopAll", "TopDay", "New", "Active"] = "TopAll"


class WikimediaPageviewsAdapter(SourceAdapter):
    provider_id = "wikimedia-pageviews"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Wikimedia Pageviews",
            description="Official Wikimedia Pageviews REST API for article attention metrics.",
            homepage="https://wikitech.wikimedia.org/wiki/Analytics/AQS/Pageviews",
            license="CC0 1.0 (pageview data)",
            attribution="Wikimedia Foundation Pageviews API",
            capabilities=(
                CapabilityDescriptor(
                    id="articles.pageviews",
                    summary="Count views of one Wikipedia article by day over a date range.",
                    input_model=PageviewsOptions,
                ),
                CapabilityDescriptor(
                    id="articles.top",
                    summary="Most-viewed Wikipedia articles for one project and day.",
                    input_model=TopArticlesOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"articles.pageviews", "articles.top"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "articles.pageviews":
            return await self._pageviews(cast(PageviewsOptions, options))
        if capability_id == "articles.top":
            return await self._top(cast(TopArticlesOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _pageviews(self, options: PageviewsOptions) -> AdapterResult:
        project = options.project or "en.wikipedia.org"
        start, end = options.window()
        path = (
            f"/api/rest_v1/metrics/pageviews/per-article/"
            f"{project}/{options.access}/user/{quote(options.article, safe='')}/daily/{start}/{end}"
        )
        result = await self._http.get(
            f"https://wikimedia.org{path}", allowed_hosts=WIKIMEDIA_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Pageviews response")
        items = as_list(body.get("items"))
        if items is None:
            raise UpstreamError("Pageviews response has no items array")
        records: list[dict[str, JsonValue]] = []
        observations: list[Primitive] = []
        for item in items:
            entry = as_dict(item)
            if entry is None:
                continue
            views = int_value(entry.get("views"))
            timestamp = text_value(entry.get("timestamp"))
            if views is None or timestamp is None:
                continue
            record: dict[str, JsonValue] = {
                "date": timestamp[:8],
                "views": views,
                "article": text_value(entry.get("article")) or options.article,
                "project": project,
            }
            records.append(record)
            observations.append(
                Observation(
                    id=f"{self.provider_id}:{project}:{options.article}:{timestamp[:8]}",
                    provider=self.provider_id,
                    title=f"Pageviews for {options.article} on {timestamp[:8]}",
                    metric="pageviews",
                    value=views,
                    unit="views",
                    observed_at=_ymd_day(timestamp),
                    dimensions={
                        "article": options.article,
                        "project": project,
                        "access": options.access,
                    },
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "article": options.article,
                "project": project,
                "days": records,
                "count": len(records),
                **unread_note(len(items) - len(records), len(items), context="Wikimedia pageviews"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=observations,
            license="CC0 1.0 (pageview data)",
            attribution="Wikimedia Foundation Pageviews API",
        )

    async def _top(self, options: TopArticlesOptions) -> AdapterResult:
        project = options.top_project()
        path = (
            f"/api/rest_v1/metrics/pageviews/top/{project}/{options.access}/"
            f"{options.date[:4]}/{options.date[4:6]}/{options.date[6:]}"
        )
        result = await self._http.get(
            f"https://wikimedia.org{path}", allowed_hosts=WIKIMEDIA_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Top pageviews response")
        items = as_list(body.get("items"))
        if items is None:
            raise UpstreamError("Top pageviews response has no items array")
        inner = as_dict(items[0]) if items else None
        articles = as_list(inner.get("articles")) if inner else None
        if articles is None:
            raise UpstreamError("Top pageviews response has no articles array")
        records: list[dict[str, JsonValue]] = []
        observations: list[Primitive] = []
        for article in articles:
            entry = as_dict(article)
            if entry is None:
                continue
            title = text_value(entry.get("article"))
            views = int_value(entry.get("views"))
            rank = int_value(entry.get("rank"))
            if title is None or views is None:
                continue
            record: dict[str, JsonValue] = {
                "article": title,
                "views": views,
                "rank": rank,
                "date": options.date,
                "project": project,
            }
            records.append(record)
            observations.append(
                Observation(
                    id=f"{self.provider_id}:{project}:{options.access}:{options.date}:{title}",
                    provider=self.provider_id,
                    title=f"#{rank} {title} on {project} for {options.date}",
                    metric="pageviews",
                    value=views,
                    unit="views",
                    observed_at=_ymd_day(options.date),
                    dimensions={"article": title, "project": project, "rank": rank},
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "date": options.date,
                "project": project,
                "articles": records,
                "count": len(records),
                **unread_note(
                    len(articles) - len(records), len(articles), context="Wikimedia top articles"
                ),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=observations,
            license="CC0 1.0 (pageview data)",
            attribution="Wikimedia Foundation Pageviews API",
        )


class GdeltAdapter(SourceAdapter):
    provider_id = "gdelt"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="GDELT 2.0 Doc API",
            description="Global news coverage search and volume timelines from the GDELT Project.",
            homepage="https://blog.gdeltproject.org/gdelt-2-0-our-global-world-in-realtime/",
            license="GDELT data provided for research use; GDELT Project terms apply",
            attribution="The GDELT Project",
            capabilities=(
                CapabilityDescriptor(
                    id="news.search",
                    summary="Search worldwide news articles matching a GDELT query.",
                    input_model=GdeltSearchOptions,
                ),
                CapabilityDescriptor(
                    id="news.volume",
                    summary="Timeline of news coverage volume for a query.",
                    input_model=GdeltVolumeOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"news.search", "news.volume"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "news.search":
            return await self._search(cast(GdeltSearchOptions, options))
        if capability_id == "news.volume":
            return await self._volume(cast(GdeltVolumeOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: GdeltSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query": options.query,
            "mode": "artlist",
            "maxrecords": options.limit,
            "format": "json",
            "sort": "datedesc",
            "timespan": "1week",
        }
        if options.start and options.end:
            params["startdatetime"] = options.start
            params["enddatetime"] = options.end
            params.pop("timespan")
        result = await self._http.get(
            "https://api.gdeltproject.org/api/v2/doc/doc", allowed_hosts=GDELT_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="GDELT response")
        # GDELT sends an empty object when no article matches.
        raw = as_list(body.get("articles")) if body else []
        if raw is None:
            raise UpstreamError("GDELT response has no articles array")
        records: list[dict[str, JsonValue]] = []
        for article in raw:
            entry = as_dict(article)
            if entry is None:
                continue
            url = text_value(entry.get("url"))
            title = text_value(entry.get("title"))
            if url is None or title is None:
                continue
            seen = text_value(entry.get("seendate"))
            records.append(
                {
                    "title": title,
                    "url": url,
                    "domain": text_value(entry.get("domain")),
                    "language": text_value(entry.get("language")),
                    "sourcecountry": text_value(entry.get("sourcecountry")),
                    "seen": seen,
                }
            )
        note = unread_note(len(raw) - len(records), len(raw), context="GDELT")
        records = _unique(records, "url")
        publications: list[Primitive] = [self._publication(record) for record in records]
        return AdapterResult(
            data={"query": options.query, "articles": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=publications,
            license="GDELT data provided for research use; GDELT Project terms apply",
            attribution="The GDELT Project",
        )

    def _publication(self, record: dict[str, JsonValue]) -> Publication:
        url = str(record["url"])
        seen = record.get("seen")
        return Publication(
            id=f"gdelt:{url}",
            provider=self.provider_id,
            title=str(record["title"]),
            url=url,
            published_at=_seen_date(seen) if isinstance(seen, str) else None,
            venue=str(record["domain"]) if record.get("domain") else None,
            attributes=record,
        )

    async def _volume(self, options: GdeltVolumeOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query": options.query,
            "mode": "timelinevol",
            "format": "json",
            "timespan": options.timespan,
        }
        result = await self._http.get(
            "https://api.gdeltproject.org/api/v2/doc/doc", allowed_hosts=GDELT_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="GDELT timeline response")
        timeline = as_list(body.get("timeline"))
        if timeline is None:
            raise UpstreamError("GDELT timeline response has no timeline array")
        records: list[dict[str, JsonValue]] = []
        observations: list[Primitive] = []
        sent = 0
        for series_entry in timeline:
            series = as_object(series_entry, context="GDELT timeline series")
            series_name = text_value(series.get("series")) or "Volume Intensity"
            points = as_list(series.get("data"))
            if points is None:
                raise UpstreamError("GDELT timeline series has no data array")
            sent += len(points)
            for point in points:
                sample = as_dict(point)
                if sample is None:
                    continue
                date_text = text_value(sample.get("date"))
                value = number_value(sample.get("value"))
                if date_text is None or value is None:
                    continue
                record: dict[str, JsonValue] = {
                    "date": date_text,
                    "value": value,
                    "series": series_name,
                }
                records.append(record)
                observations.append(
                    Observation(
                        id=f"gdelt:{series_name}:{date_text}",
                        provider=self.provider_id,
                        title=f"Coverage volume for '{options.query}' at {date_text}",
                        metric="article_volume",
                        value=value,
                        observed_at=_parse_loose_datetime(date_text),
                        dimensions={"query": options.query, "series": series_name},
                        attributes=record,
                    )
                )
        return AdapterResult(
            data={
                "query": options.query,
                "timeline": records,
                "count": len(records),
                **unread_note(sent - len(records), sent, context="GDELT"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=observations,
            license="GDELT data provided for research use; GDELT Project terms apply",
            attribution="The GDELT Project",
        )


def _parse_loose_datetime(value: str) -> datetime | None:
    for candidate in (value, value.replace(" ", "T")):
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


class MastodonAdapter(SourceAdapter):
    provider_id = "mastodon"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Mastodon (mastodon.social)",
            description="Public tag trends and the public timeline from mastodon.social.",
            homepage="https://docs.joinmastodon.org/methods/trends/",
            license="Content rights remain with authors; Mastodon public API terms apply",
            attribution="mastodon.social public API",
            capabilities=(
                CapabilityDescriptor(
                    id="trends.tags",
                    summary="Hashtags trending on mastodon.social with usage counts.",
                    input_model=TrendsTagsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"trends.tags"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "trends.tags":
            return await self._trends(cast(TrendsTagsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _trends(self, options: TrendsTagsOptions) -> AdapterResult:
        result = await self._http.get(
            "https://mastodon.social/api/v1/trends/tags",
            allowed_hosts=MASTODON_HOSTS,
            params={"limit": options.limit},
        )
        ensure_success(result, provider=self.provider_id)
        tags = as_list(result.json())
        if tags is None:
            raise UpstreamError("Mastodon trends response is not an array")
        records: list[dict[str, JsonValue]] = []
        observations: list[Primitive] = []
        for tag in tags:
            entry = as_dict(tag)
            if entry is None:
                continue
            name = text_value(entry.get("name"))
            history = as_list(entry.get("history"))
            uses = 0
            accounts = 0
            for day in history or []:
                sample = as_dict(day)
                if sample is None:
                    continue
                uses += int_value(sample.get("uses")) or 0
                accounts += int_value(sample.get("accounts")) or 0
            if name is None or history is None:
                continue
            record: dict[str, JsonValue] = {
                "tag": name,
                "url": text_value(entry.get("url")),
                "uses_7d": uses,
                "accounts_7d": accounts,
            }
            records.append(record)
            observations.append(
                Observation(
                    id=f"mastodon:trend:{name}",
                    provider=self.provider_id,
                    title=f"#{name} used {uses} times in the last week",
                    metric="tag_uses",
                    value=uses,
                    unit="uses",
                    dimensions={"tag": name, "accounts": accounts},
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "tags": records,
                "count": len(records),
                **unread_note(len(tags) - len(records), len(tags), context="Mastodon"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=observations,
            license="Content rights remain with authors; Mastodon public API terms apply",
            attribution="mastodon.social public API",
        )

class LemmyAdapter(SourceAdapter):
    provider_id = "lemmy"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Lemmy (lemmy.world)",
            description="Public post search across Lemmy communities on lemmy.world.",
            homepage="https://lemmy.world/api/v3/docs",
            license="Community content per forum rules; Lemmy is AGPLv3",
            attribution="lemmy.world public API",
            capabilities=(
                CapabilityDescriptor(
                    id="posts.search",
                    summary="Search Lemmy posts by keyword across communities.",
                    input_model=LemmySearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"posts.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "posts.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        resolved = cast(LemmySearchOptions, options)
        params: dict[str, str | int | float | bool | None] = {
            "q": resolved.query,
            "type_": "Posts",
            "sort": resolved.sort,
            "limit": resolved.limit,
        }
        result = await self._http.get(
            "https://lemmy.world/api/v3/search", allowed_hosts=LEMMY_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Lemmy response")
        posts = as_list(body.get("posts"))
        if posts is None:
            raise UpstreamError("Lemmy response has no posts array")
        records: list[dict[str, JsonValue]] = []
        publications: list[Primitive] = []
        for wrapper in posts:
            entry = as_dict(wrapper)
            if entry is None:
                continue
            post = as_dict(entry.get("post")) or {}
            counts = as_dict(entry.get("counts")) or {}
            community = as_dict(entry.get("community")) or {}
            name = text_value(post.get("name"))
            post_id = int_value(post.get("id"))
            if name is None or post_id is None:
                continue
            published = text_value(post.get("published"))
            record: dict[str, JsonValue] = {
                "title": name,
                "url": text_value(post.get("ap_id")),
                "community": text_value(community.get("name")) if community else None,
                "score": int_value(counts.get("score")),
                "comments": int_value(counts.get("comments")),
                "published": published,
                "link": text_value(post.get("url")),
            }
            records.append(record)
            publications.append(
                Publication(
                    id=f"lemmy:{post_id}",
                    provider=self.provider_id,
                    title=name,
                    url=text_value(post.get("ap_id")),
                    published_at=_parse_loose_datetime(published) if published else None,
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "query": resolved.query,
                "posts": records,
                "count": len(records),
                **unread_note(len(posts) - len(records), len(posts), context="Lemmy"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=publications,
            license="Community content per forum rules; Lemmy is AGPLv3",
            attribution="lemmy.world public API",
        )


class LobstersAdapter(SourceAdapter):
    provider_id = "lobsters"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Lobsters",
            description="Hottest stories from the Lobsters technical community via its JSON feed.",
            homepage="https://lobste.rs",
            license="Story content rights remain with authors; Lobsters site terms apply",
            attribution="Lobsters JSON feed",
            capabilities=(
                CapabilityDescriptor(
                    id="stories.list",
                    summary="Hottest Lobsters stories with scores, tags and discussion counts.",
                    input_model=LobstersListOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"stories.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "stories.list":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        resolved = cast(LobstersListOptions, options)
        result = await self._http.get(
            "https://lobste.rs/hottest.json",
            allowed_hosts=LOBSTERS_HOSTS,
            params={"page": resolved.page},
        )
        ensure_success(result, provider=self.provider_id)
        stories = as_list(result.json())
        if stories is None:
            raise UpstreamError("Lobsters response is not an array")
        records: list[dict[str, JsonValue]] = []
        publications: list[Primitive] = []
        for story in stories:
            entry = as_dict(story)
            if entry is None:
                continue
            short_id = text_value(entry.get("short_id"))
            title = text_value(entry.get("title"))
            if short_id is None or title is None:
                continue
            created = text_value(entry.get("created_at"))
            record: dict[str, JsonValue] = {
                "title": title,
                "url": text_value(entry.get("short_id_url")),
                "external_url": text_value(entry.get("url")),
                "score": int_value(entry.get("score")),
                "comments": int_value(entry.get("comment_count")),
                "tags": [str(t) for t in (as_list(entry.get("tags")) or []) if text_value(t)],
                "submitter": text_value(entry.get("submitter_user")),
                "created_at": created,
            }
            records.append(record)
            publications.append(
                Publication(
                    id=f"lobsters:{short_id}",
                    provider=self.provider_id,
                    title=title,
                    url=text_value(record["url"]),
                    published_at=_parse_loose_datetime(created) if created else None,
                    labels=record["tags"],
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "page": resolved.page,
                "stories": records,
                "count": len(records),
                **unread_note(len(stories) - len(records), len(stories), context="Lobsters"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=publications,
            license="Story content rights remain with authors; Lobsters site terms apply",
            attribution="Lobsters JSON feed",
        )


class OpenRouterAdapter(SourceAdapter):
    provider_id = "openrouter"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenRouter model catalog",
            description="Public AI model listings with context lengths and pricing.",
            homepage="https://openrouter.ai/docs#models",
            license="Model metadata via OpenRouter public API",
            attribution="OpenRouter",
            capabilities=(
                CapabilityDescriptor(
                    id="models.list",
                    summary="List publicly cataloged AI models with pricing and context limits.",
                    input_model=EmptyOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"models.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "models.list":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        result = await self._http.get(
            "https://openrouter.ai/api/v1/models", allowed_hosts=OPENROUTER_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="OpenRouter response")
        models = as_list(body.get("data"))
        if models is None:
            raise UpstreamError("OpenRouter response has no data array")
        records: list[dict[str, JsonValue]] = []
        entities: list[Primitive] = []
        for model in models:
            entry = as_dict(model)
            if entry is None:
                continue
            slug = text_value(entry.get("id"))
            name = text_value(entry.get("name"))
            if slug is None or name is None:
                continue
            pricing = as_dict(entry.get("pricing")) or {}
            record: dict[str, JsonValue] = {
                "id": slug,
                "name": name,
                "context_length": int_value(entry.get("context_length")),
                "prompt_price": number_value(pricing.get("prompt")),
                "completion_price": number_value(pricing.get("completion")),
            }
            records.append(record)
            entities.append(
                Entity(
                    id=f"openrouter:{slug}",
                    provider=self.provider_id,
                    title=name,
                    entity_type="ai_model",
                    name=name,
                    identifiers={"openrouter_id": slug},
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "models": records,
                "count": len(records),
                **unread_note(len(models) - len(records), len(models), context="OpenRouter"),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=entities,
            license="Model metadata via OpenRouter public API",
            attribution="OpenRouter",
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        WikimediaPageviewsAdapter(http),
        GdeltAdapter(http),
        MastodonAdapter(http),
        LemmyAdapter(http),
        LobstersAdapter(http),
        OpenRouterAdapter(http),
    ]
