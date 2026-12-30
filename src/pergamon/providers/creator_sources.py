"""Public creator and customer-feedback sources: Bluesky profiles and Steam reviews.

Bluesky follower counts describe one account on Bluesky. They are not audience reach,
demographics or location. Steam reviews describe one app's public reviews on Steam, not a
venue, a region or a creator's wider audience.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    parse_datetime,
    text_value,
)
from pergamon.primitives import Discussion, Observation, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_object, unread_note

BLUESKY_HOSTS = ("public.api.bsky.app",)
STEAM_HOSTS = ("api.steampowered.com",)
BLUESKY_API = "https://public.api.bsky.app/xrpc"
STEAM_REVIEWS_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"

BLUESKY_NOTICE = (
    "Followers are Bluesky followers of this one account. They are not audience size, "
    "demographics or location, and the topic evidence comes from the account's own profile text."
)
STEAM_NOTICE = (
    "Totals and reviews are public Steam reviews for this app ID only. They say nothing "
    "about a venue, region or any creator's wider audience."
)

_ACTOR = r"^(did:(plc|web):[A-Za-z0-9._:%-]{4,200}|[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+)$"
_STOP_WORDS = {"the", "and", "for", "with", "from", "that"}
_MAX_PROFILE_BATCH = 25  # app.bsky.actor.getProfiles accepts up to 25 actors


class BlueskySearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=10, ge=1, le=_MAX_PROFILE_BATCH)
    require_topic_evidence: bool = True


class BlueskyProfileOptions(BaseModel, extra="forbid"):
    actor: str = Field(min_length=4, max_length=253, pattern=_ACTOR)


class SteamReviewsOptions(BaseModel, extra="forbid"):
    app_id: int = Field(ge=1, le=2_147_483_647)
    limit: int = Field(default=5, ge=1, le=20)
    language: str = Field(default="all", pattern=r"^[a-z]{2,10}(-[A-Za-z]{2,8})?$|^all$")
    sort: Literal["recent", "updated"] = "recent"


def _terms(query: str) -> list[str]:
    seen: list[str] = []
    for token in re.findall(r"[^\W_]{2,}", query.lower()):
        if token not in _STOP_WORDS and token not in seen:
            seen.append(token)
    return seen


def _topic_evidence(profile: dict[str, JsonValue], terms: list[str]) -> dict[str, JsonValue]:
    fields = {
        "display_name": (text_value(profile.get("displayName")) or "").lower(),
        "description": (text_value(profile.get("description")) or "").lower(),
    }
    matched: list[JsonValue] = []
    where: list[JsonValue] = []
    for term in terms:
        hit = [name for name, text in fields.items() if re.search(rf"\b{re.escape(term)}", text)]
        if hit:
            matched.append(term)
            where.extend(name for name in hit if name not in where)
    return {"matched_terms": matched, "matched_in": where}


def _profile_record(
    profile: dict[str, JsonValue], retrieved_at: str
) -> dict[str, JsonValue] | None:
    did = text_value(profile.get("did"))
    handle = text_value(profile.get("handle"))
    followers = int_value(profile.get("followersCount"))
    if did is None or handle is None or followers is None:
        return None
    return {
        "did": did,
        "handle": handle,
        "display_name": text_value(profile.get("displayName")),
        "description": (text_value(profile.get("description")) or "")[:500] or None,
        "followers_count": followers,
        "follows_count": int_value(profile.get("followsCount")),
        "posts_count": int_value(profile.get("postsCount")),
        "created_at": text_value(profile.get("createdAt")),
        "indexed_at": text_value(profile.get("indexedAt")),
        "profile_url": f"https://bsky.app/profile/{did}",
        "counts_retrieved_at": retrieved_at,
    }


def _person(provider: str, record: dict[str, JsonValue]) -> Person:
    did = str(record["did"])
    handle = str(record["handle"])
    return Person(
        id=f"{provider}:{did}",
        provider=provider,
        title=text_value(record.get("display_name")) or handle,
        name=text_value(record.get("display_name")) or handle,
        summary=text_value(record.get("description")),
        url=text_value(record.get("profile_url")),
        identifiers={"bluesky_did": did, "bluesky_handle": handle},
        published_at=parse_datetime(record.get("created_at")),
        updated_at=parse_datetime(record.get("indexed_at")),
        attributes=record,
    )


class BlueskyAdapter(SourceAdapter):
    provider_id = "bluesky"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Bluesky public profiles",
            description=(
                "Keyless public Bluesky profile search with follower counts, matched to the "
                "query by the account's own profile text. Account-level only."
            ),
            homepage="https://docs.bsky.app/docs/api/app-bsky-actor-search-actors",
            license=(
                "Public profile data; Bluesky Terms of Service apply "
                "(https://bsky.social/about/support/tos)"
            ),
            attribution="Bluesky public AppView API (public.api.bsky.app)",
            capabilities=(
                CapabilityDescriptor(
                    id="profiles.search",
                    summary=(
                        "Search public Bluesky profiles and return follower counts and the "
                        "profile-text terms that match the topic."
                    ),
                    input_model=BlueskySearchOptions,
                ),
                CapabilityDescriptor(
                    id="profiles.get",
                    summary="One public Bluesky profile by DID or handle, with follower counts.",
                    input_model=BlueskyProfileOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"profiles.search", "profiles.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "profiles.search":
            return await self._search(cast(BlueskySearchOptions, options))
        if capability_id == "profiles.get":
            return await self._get(cast(BlueskyProfileOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BlueskySearchOptions) -> AdapterResult:
        found = await self._http.get(
            f"{BLUESKY_API}/app.bsky.actor.searchActors",
            allowed_hosts=BLUESKY_HOSTS,
            params={"q": options.query, "limit": options.limit},
        )
        ensure_success(found, provider=self.provider_id)
        actors = as_list(as_object(found.json(), context="Bluesky search").get("actors"))
        if actors is None:
            raise UpstreamError("Bluesky search response has no actors array")
        dids = [
            did
            for actor in actors
            if (entry := as_dict(actor)) is not None and (did := text_value(entry.get("did")))
        ]
        source_urls = [found.url]
        profiles: dict[str, dict[str, JsonValue]] = {}
        if dids:
            query = "&".join(f"actors={quote(did, safe='')}" for did in dids[:_MAX_PROFILE_BATCH])
            detail = await self._http.get(
                f"{BLUESKY_API}/app.bsky.actor.getProfiles?{query}",
                allowed_hosts=BLUESKY_HOSTS,
            )
            ensure_success(detail, provider=self.provider_id)
            source_urls.append(detail.url)
            listed = as_list(as_object(detail.json(), context="Bluesky profiles").get("profiles"))
            if listed is None:
                raise UpstreamError("Bluesky profiles response has no profiles array")
            for item in listed:
                profile = as_dict(item)
                did = text_value(profile.get("did")) if profile else None
                if profile is not None and did is not None:
                    profiles[did] = profile
        retrieved_at = datetime.now(tz=UTC).isoformat(timespec="seconds")
        terms = _terms(options.query)
        records: list[dict[str, JsonValue]] = []
        people: list[Primitive] = []
        without_evidence = unread = 0
        for did in dids:
            profile = profiles.get(did)
            record = _profile_record(profile, retrieved_at) if profile is not None else None
            if profile is None or record is None:
                unread += 1
                continue
            evidence = _topic_evidence(profile, terms)
            if options.require_topic_evidence and not evidence["matched_terms"]:
                without_evidence += 1
                continue
            record["topic_evidence"] = evidence
            records.append(record)
            people.append(_person(self.provider_id, record))
        note = unread_note(
            len(actors) - len(dids) + unread, len(actors), context="the Bluesky search"
        )
        return AdapterResult(
            data={
                "query": options.query,
                "profiles": records,
                "count": len(records),
                "searched": len(dids),
                "excluded_without_topic_evidence": without_evidence,
                "notice": " ".join([BLUESKY_NOTICE, *(str(text) for text in note.values())]),
            },
            source_urls=source_urls,
            upstream_status=found.status_code,
            primitives=people,
            cache_ttl_seconds=900,
        )

    async def _get(self, options: BlueskyProfileOptions) -> AdapterResult:
        result = await self._http.get(
            f"{BLUESKY_API}/app.bsky.actor.getProfile",
            allowed_hosts=BLUESKY_HOSTS,
            params={"actor": options.actor},
        )
        ensure_success(result, provider=self.provider_id)
        profile = as_object(result.json(), context="Bluesky profile")
        retrieved_at = datetime.now(tz=UTC).isoformat(timespec="seconds")
        record = _profile_record(profile, retrieved_at)
        if record is None:
            raise UpstreamError("Bluesky profile has no DID, handle or follower count")
        return AdapterResult(
            data={"profile": record, "count": 1, "notice": BLUESKY_NOTICE},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=[_person(self.provider_id, record)],
            cache_ttl_seconds=900,
        )


class SteamReviewsAdapter(SourceAdapter):
    provider_id = "steam-reviews"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Steam public reviews",
            description=(
                "Keyless aggregate review counts and recent public reviews (text, author metadata, "
                "votes and timestamps) for one Steam app ID."
            ),
            homepage="https://partner.steamgames.com/doc/webapi/IUserReviewsService",
            license=(
                "Public Steam review data; Steam Web API Terms of Use apply "
                "(https://steamcommunity.com/dev/apiterms)"
            ),
            attribution="Valve Steam Web API (IUserReviewsService/GetAppReviews)",
            capabilities=(
                CapabilityDescriptor(
                    id="reviews.app",
                    summary=(
                        "Total, positive and negative public review counts and recent reviews "
                        "with text, author metadata, timestamps and vote counts for a Steam app ID."
                    ),
                    input_model=SteamReviewsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"reviews.app"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "reviews.app":
            return await self._reviews(cast(SteamReviewsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _reviews(self, options: SteamReviewsOptions) -> AdapterResult:
        result = await self._http.get(
            STEAM_REVIEWS_URL,
            allowed_hosts=STEAM_HOSTS,
            params={
                "appid": options.app_id,
                "filter": 1 if options.sort == "recent" else 2,
                "languages[0]": options.language,
                "num_per_page": options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(
            as_object(result.json(), context="Steam reviews").get("response"),
            context="Steam reviews response",
        )
        app = options.app_id
        retrieved_at = datetime.now(tz=UTC)
        summary = as_dict(body.get("query_summary"))
        reviews = as_list(body.get("reviews")) or []
        primitives: list[Primitive] = []
        counts: dict[str, JsonValue] | None = None
        if summary is not None:
            total = int_value(summary.get("total_reviews"))
            positive = int_value(summary.get("total_positive"))
            negative = int_value(summary.get("total_negative"))
            if total is not None and positive is not None and negative is not None:
                counts = {
                    "total_reviews": total,
                    "total_positive": positive,
                    "total_negative": negative,
                    "review_score": int_value(summary.get("review_score")),
                    "review_score_desc": text_value(summary.get("review_score_desc")),
                }
                primitives.append(
                    Observation(
                        id=f"{self.provider_id}:{app}:summary",
                        provider=self.provider_id,
                        title=f"Steam app {app} has {total} public reviews",
                        url=f"https://store.steampowered.com/app/{app}/",
                        identifiers={"steam_app_id": str(app)},
                        metric="steam_reviews_total",
                        value=total,
                        unit="reviews",
                        observed_at=retrieved_at,
                        dimensions={k: v for k, v in counts.items() if k != "total_reviews"},
                    )
                )
        # Steam answers an unknown app with an empty object.
        if body and not reviews and counts is None and (summary or "reviews" not in body):
            raise UpstreamError(
                "Steam sent no readable reviews or totals, so this is not evidence that the app "
                "has none"
            )
        recent: list[dict[str, JsonValue]] = []
        for item in reviews:
            review = as_dict(item)
            if review is None:
                continue
            review_id = text_value(review.get("recommendationid"))
            created = number_value(review.get("timestamp_created"))
            if review_id is None or created is None:
                continue
            author_raw = as_dict(review.get("author"))
            author: dict[str, JsonValue] | None = None
            author_steamid: str | None = None
            if author_raw is not None:
                author_steamid = text_value(author_raw.get("steamid"))
                author = {
                    k: v
                    for k, v in (
                        ("steamid", author_steamid),
                        ("num_games_owned", int_value(author_raw.get("num_games_owned"))),
                        ("num_reviews", int_value(author_raw.get("num_reviews"))),
                        ("playtime_forever", int_value(author_raw.get("playtime_forever"))),
                        (
                            "playtime_last_two_weeks",
                            int_value(author_raw.get("playtime_last_two_weeks")),
                        ),
                        ("playtime_at_review", int_value(author_raw.get("playtime_at_review"))),
                        ("last_played", _timestamp(author_raw.get("last_played"))),
                    )
                    if v is not None
                } or None
            review_text = text_value(review.get("review"))
            record: dict[str, JsonValue] = {
                "review_id": review_id,
                "review": review_text,
                "author": author,
                "voted_up": review.get("voted_up")
                if isinstance(review.get("voted_up"), bool)
                else None,
                "language": text_value(review.get("language")),
                "created_at": datetime.fromtimestamp(created, tz=UTC).isoformat(),
                "updated_at": _timestamp(review.get("timestamp_updated")),
                "votes_up": int_value(review.get("votes_up")),
                "votes_funny": int_value(review.get("votes_funny")),
                "comment_count": int_value(review.get("comment_count")),
                "written_during_early_access": review.get("written_during_early_access") is True,
            }
            recent.append(record)
            primitives.append(
                Discussion(
                    id=f"{self.provider_id}:{app}:{review_id}",
                    provider=self.provider_id,
                    title=f"Steam review {review_id} for app {app}",
                    summary=review_text,
                    author=author_steamid,
                    identifiers={"steam_app_id": str(app), "steam_review_id": review_id},
                    published_at=parse_datetime(record["created_at"]),
                    updated_at=parse_datetime(record["updated_at"]),
                    score=record["votes_up"] if isinstance(record["votes_up"], int) else None,
                    comment_count=record["comment_count"]
                    if isinstance(record["comment_count"], int)
                    else None,
                    attributes=record,
                )
            )
        note = unread_note(len(reviews) - len(recent), len(reviews), context="the Steam reviews")
        return AdapterResult(
            data={
                "app_id": app,
                "summary": counts,
                "reviews": recent,
                "count": len(recent),
                "retrieved_at": retrieved_at.isoformat(timespec="seconds"),
                "notice": " ".join([STEAM_NOTICE, *(str(text) for text in note.values())]),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=600,
        )


def _timestamp(value: JsonValue | None) -> str | None:
    seconds = number_value(value)
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat() if seconds is not None else None


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [BlueskyAdapter(http), SteamReviewsAdapter(http)]
