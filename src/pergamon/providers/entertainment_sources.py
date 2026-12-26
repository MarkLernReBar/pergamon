"""Media, entertainment and sports: TVMaze, iTunes, MusicBrainz, radio-browser, Deezer,
MLB Stats, NHL, OpenLigaDB, Chess.com, Jolpica F1."""

from __future__ import annotations

import re
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import (
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Entity, Event, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, unread_note

TVMAZE_HOSTS = ("api.tvmaze.com",)
ITUNES_HOSTS = ("itunes.apple.com",)
MUSICBRAINZ_HOSTS = ("musicbrainz.org",)
RADIO_BROWSER_HOSTS = ("de1.api.radio-browser.info",)
DEEZER_HOSTS = ("api.deezer.com",)
MLB_HOSTS = ("statsapi.mlb.com",)
NHL_HOSTS = ("api.nhle.com",)
OPENLIGA_HOSTS = ("api.openligadb.de",)
CHESS_HOSTS = ("api.chess.com",)
JOLPICA_HOSTS = ("api.jolpi.ca",)

_TAG = re.compile(r"<[^>]+>")


def _clean(value: str | None) -> str | None:
    return _TAG.sub("", value).strip() if value else None


def _text(item: dict[str, JsonValue] | None, *keys: str) -> str | None:
    if item is None:
        return None
    for key in keys:
        value = text_value(item.get(key))
        if value is not None:
            return value
    return None


def _number(item: dict[str, JsonValue] | None, *keys: str) -> float | None:
    if item is None:
        return None
    for key in keys:
        value = number_value(item.get(key))
        if value is not None:
            return value
    return None


def _contains(query: str, *values: str | None) -> bool:
    return any(query in value.lower() for value in values if value)


class _AdapterBase(SourceAdapter):
    """Shared plumbing: one capability, one options model, one allowlisted host set."""

    provider_id = ""
    display_name = ""
    description_text = ""
    homepage_url = ""
    license_text = ""
    attribution_text = ""
    capability_id = ""
    capability_summary = ""
    hosts: tuple[str, ...] = ()
    options_model: type[BaseModel]
    data_key = "items"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name=self.display_name,
            description=self.description_text,
            homepage=self.homepage_url,
            license=self.license_text,
            attribution=self.attribution_text,
            capabilities=(
                CapabilityDescriptor(
                    id=self.capability_id,
                    summary=self.capability_summary,
                    input_model=self.options_model,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {self.capability_id}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != self.capability_id:
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await self._run(options)

    async def _run(self, options: BaseModel) -> AdapterResult:
        raise NotImplementedError

    def _finish(
        self,
        records: list[dict[str, JsonValue]],
        primitives: list[Primitive],
        url: str,
        status: int,
        *,
        extra: dict[str, JsonValue] | None = None,
    ) -> AdapterResult:
        data: dict[str, JsonValue] = {
            self.data_key: cast(JsonValue, records),
            "count": len(primitives),
        }
        if extra:
            data.update(extra)
        return AdapterResult(
            data=data,
            source_urls=[url],
            upstream_status=status,
            primitives=primitives,
            license=self.license_text,
            attribution=self.attribution_text,
        )

    async def _get(
        self, url: str, params: dict[str, str | int | float | bool | None] | None = None
    ) -> HttpResult:
        return await self._http.get(url, allowed_hosts=self.hosts, params=params)


class _EntitySearchAdapter(_AdapterBase):
    """Base for providers whose capability returns Entity primitives."""

    entity_type = "entity"

    def _entity(
        self,
        reference: str,
        name: str,
        *,
        url: str | None = None,
        summary: str | None = None,
        labels: list[str] | None = None,
        identifiers: dict[str, str] | None = None,
        attributes: dict[str, JsonValue] | None = None,
    ) -> Entity:
        return Entity(
            id=primitive_id(self.provider_id, reference),
            provider=self.provider_id,
            title=name,
            name=name,
            url=url,
            summary=summary,
            labels=labels or [],
            entity_type=self.entity_type,
            identifiers=identifiers or {},
            attributes=attributes or {},
        )


class TvMazeSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=5, ge=1, le=20)


class TvMazeAdapter(_EntitySearchAdapter):
    provider_id = "tvmaze"
    display_name = "TVMaze"
    description_text = "TV show discovery over the free TVMaze API."
    homepage_url = "https://www.tvmaze.com"
    license_text = "TVMaze API free for non-commercial use; data (c) TVMaze and contributors"
    attribution_text = "TVMaze (tvmaze.com)"
    capability_id = "shows.search"
    capability_summary = "Search TV shows by title; returns names, network, premiere and status."
    hosts = TVMAZE_HOSTS
    options_model = TvMazeSearchOptions
    data_key = "shows"
    entity_type = "tv_show"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(TvMazeSearchOptions, options)
        result = await self._get("https://api.tvmaze.com/search/shows", params={"q": opts.query})
        ensure_success(result, provider=self.provider_id)
        hits = as_list(result.json(), context="TVMaze response")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for hit in hits:
            hit_body = as_object(hit, context="TVMaze hit")
            show = as_object(hit_body.get("show"), context="TVMaze show")
            show_id = int_value(show.get("id"))
            name = text_value(show.get("name"))
            if show_id is None or name is None:
                skipped += 1
                continue
            network = as_object(show.get("network")) if show.get("network") else None
            genres = [
                v for v in as_list(show.get("genres"), context="genres") if isinstance(v, str)
            ]
            record: dict[str, JsonValue] = {
                "id": show_id,
                "name": name,
                "url": text_value(show.get("url")),
                "premiered": text_value(show.get("premiered")),
                "status": text_value(show.get("status")),
                "language": text_value(show.get("language")),
                "genres": cast(JsonValue, genres),
                "network": text_value(network.get("name")) if network else None,
                "rating": number_value(as_object(show.get("rating")).get("average"))
                if show.get("rating")
                else None,
                "summary": _clean(text_value(show.get("summary"))),
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"show/{show_id}",
                    name,
                    url=text_value(show.get("url")),
                    summary=_clean(text_value(show.get("summary"))),
                    labels=genres,
                    identifiers={"tvmaze_id": str(show_id)},
                    attributes=record,
                )
            )
            if len(primitives) >= opts.limit:
                break
        return self._finish(
            records[: len(primitives)],
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(hits), context=self.display_name),
        )


class ItunesSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=120)
    media: Literal[
        "music", "movie", "podcast", "musicVideo", "tvShow", "audiobook", "shortFilm", "ebook"
    ] = "music"
    limit: int = Field(default=5, ge=1, le=25)


_APP_ENTITIES = {"iphone": "software", "ipad": "iPadSoftware", "mac": "macSoftware"}
_APP_KINDS = {"software", "mac-software"}


def _store_country(value: str) -> str:
    if len(value) != 2 or not value.isascii() or not value.isalpha():
        raise ValueError("country must be a two-letter App Store country code such as us or gb")
    return value.upper()


class ItunesAppSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=120)
    country: str = Field(default="us", min_length=2, max_length=2)
    platform: Literal["iphone", "ipad", "mac"] = "iphone"
    limit: int = Field(default=5, ge=1, le=25)

    @model_validator(mode="after")
    def _normalise_country(self) -> ItunesAppSearchOptions:
        self.country = _store_country(self.country)
        return self


class ItunesAppGetOptions(BaseModel, extra="forbid"):
    app_id: int = Field(ge=1, le=10**15)
    country: str = Field(default="us", min_length=2, max_length=2)

    @model_validator(mode="after")
    def _normalise_country(self) -> ItunesAppGetOptions:
        self.country = _store_country(self.country)
        return self


class ItunesEpisodesOptions(BaseModel, extra="forbid"):
    podcast_id: int = Field(ge=1, le=10**15)
    country: str = Field(default="us", min_length=2, max_length=2)
    limit: int = Field(default=10, ge=1, le=50)

    @model_validator(mode="after")
    def _normalise_country(self) -> ItunesEpisodesOptions:
        self.country = _store_country(self.country)
        return self


def _result_rows(result: HttpResult, context: str) -> list[dict[str, JsonValue]]:
    body = as_object(result.json(), context=f"{context} response")
    rows = [
        as_object(item, context=f"{context} result")
        for item in as_list(body.get("results"), context=f"{context} results")
    ]
    if rows and not any(row.get("kind") or row.get("wrapperType") for row in rows):
        raise UpstreamError(f"The {context} results do not say what they are")
    return rows


class ItunesAdapter(_EntitySearchAdapter):
    provider_id = "itunes"
    display_name = "iTunes Search"
    description_text = (
        "Apple iTunes Search API for music, films, podcasts, books, TV and App Store software."
    )
    homepage_url = "https://performance-partners.apple.com/search-api"
    license_text = "Apple iTunes Search API under Apple Media Services terms; content (c) Apple"
    attribution_text = "Apple iTunes Search"
    capability_id = "media.search"
    capability_summary = "Search iTunes by movie, podcast, music, TV, audiobook or ebook title."
    hosts = ITUNES_HOSTS
    options_model = ItunesSearchOptions
    data_key = "media"
    entity_type = "itunes_media"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(ItunesSearchOptions, options)
        result = await self._get(
            "https://itunes.apple.com/search",
            params={"term": opts.query, "media": opts.media, "limit": opts.limit},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="iTunes response")
        items = as_list(body.get("results"), context="iTunes results")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="iTunes result")
            name = _text(row, "trackName", "collectionName", "artistName", "kind")
            external_id = int_value(row.get("trackId")) or int_value(row.get("collectionId"))
            if name is None or external_id is None:
                skipped += 1
                continue
            record: dict[str, JsonValue] = {
                "id": external_id,
                "kind": text_value(row.get("kind")),
                "name": name,
                "artist": text_value(row.get("artistName")),
                "album": text_value(row.get("collectionName")),
                "genre": text_value(row.get("primaryGenreName")),
                "released_at": text_value(row.get("releaseDate")),
                "url": _text(row, "trackViewUrl", "collectionViewUrl", "artistViewUrl"),
                "preview_url": text_value(row.get("previewUrl")),
                "artwork_url": text_value(row.get("artworkUrl100")),
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"{record['kind'] or 'item'}/{external_id}",
                    name,
                    url=_text(row, "trackViewUrl", "collectionViewUrl", "artistViewUrl"),
                    labels=[str(record["genre"])] if record["genre"] else None,
                    identifiers={"itunes_id": str(external_id)},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )

    def describe(self) -> ProviderDescriptor:
        base = super().describe()
        return base.model_copy(
            update={
                "capabilities": (
                    *base.capabilities,
                    CapabilityDescriptor(
                        id="apps.search",
                        summary=(
                            "Search App Store software by title in one store country; returns "
                            "app ID, publisher, ratings, price and store URL."
                        ),
                        input_model=ItunesAppSearchOptions,
                    ),
                    CapabilityDescriptor(
                        id="apps.get",
                        summary=(
                            "Look up an App Store ID for publisher, ratings, price and URL. "
                            "Confirm the storefront country first. The API defaults to US."
                        ),
                        input_model=ItunesAppGetOptions,
                    ),
                    CapabilityDescriptor(
                        id="podcasts.episodes",
                        summary=(
                            "List recent episodes of one podcast by its numeric iTunes ID in "
                            "one store country."
                        ),
                        input_model=ItunesEpisodesOptions,
                    ),
                )
            }
        )

    def primitive_capabilities(self) -> set[str]:
        return {self.capability_id, "apps.search", "apps.get", "podcasts.episodes"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "apps.search":
            return await self._apps_search(cast(ItunesAppSearchOptions, options))
        if capability_id == "apps.get":
            return await self._apps_get(cast(ItunesAppGetOptions, options))
        if capability_id == "podcasts.episodes":
            return await self._podcast_episodes(cast(ItunesEpisodesOptions, options))
        return await super().execute(capability_id, options, request_id=request_id)

    async def _apps_search(self, opts: ItunesAppSearchOptions) -> AdapterResult:
        result = await self._get(
            "https://itunes.apple.com/search",
            params={
                "term": opts.query,
                "media": "software",
                "entity": _APP_ENTITIES[opts.platform],
                "country": opts.country,
                "limit": opts.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        rows = _result_rows(result, "iTunes app")
        for row in rows:
            built = self._app_record(row, opts.country)
            if built is None:
                continue
            records.append(built[0])
            primitives.append(built[1])
        note = unread_note(len(rows) - len(records), len(rows), context="the App Store search")
        return self._keyed("apps", records, primitives, result, opts.country, extra=note)

    async def _apps_get(self, opts: ItunesAppGetOptions) -> AdapterResult:
        result = await self._get(
            "https://itunes.apple.com/lookup",
            params={"id": opts.app_id, "country": opts.country},
        )
        ensure_success(result, provider=self.provider_id)
        for row in _result_rows(result, "iTunes app"):
            built = self._app_record(row, opts.country)
            if built is not None and built[0]["id"] == opts.app_id:
                return self._keyed("apps", [built[0]], [built[1]], result, opts.country)
        raise ResourceNotFound(
            f"No App Store software with ID {opts.app_id} in the {opts.country} store"
        )

    def _app_record(
        self, row: dict[str, JsonValue], country: str
    ) -> tuple[dict[str, JsonValue], Entity] | None:
        app_id = int_value(row.get("trackId"))
        name = text_value(row.get("trackName"))
        kind = text_value(row.get("kind"))
        if app_id is None or name is None or (kind or "").lower() not in _APP_KINDS:
            return None
        url = text_value(row.get("trackViewUrl"))
        description = text_value(row.get("description"))
        genre = text_value(row.get("primaryGenreName"))
        genres = row.get("genres")
        record: dict[str, JsonValue] = {
            "id": app_id,
            "name": name,
            "kind": kind,
            "bundle_id": text_value(row.get("bundleId")),
            "publisher": _text(row, "sellerName", "artistName"),
            "developer": text_value(row.get("artistName")),
            "developer_id": int_value(row.get("artistId")),
            "publisher_url": text_value(row.get("sellerUrl")),
            "average_rating": _number(row, "averageUserRating"),
            "rating_count": int_value(row.get("userRatingCount")),
            "current_version_average_rating": _number(row, "averageUserRatingForCurrentVersion"),
            "current_version_rating_count": int_value(row.get("userRatingCountForCurrentVersion")),
            "version": text_value(row.get("version")),
            "genre": genre,
            "genres": [g for g in genres if isinstance(g, str)] if isinstance(genres, list) else [],
            "price": _number(row, "price"),
            "formatted_price": text_value(row.get("formattedPrice")),
            "currency": text_value(row.get("currency")),
            "released_at": text_value(row.get("releaseDate")),
            "current_version_released_at": text_value(row.get("currentVersionReleaseDate")),
            "minimum_os_version": text_value(row.get("minimumOsVersion")),
            "content_rating": text_value(row.get("contentAdvisoryRating")),
            "description": description,
            "url": url,
            "artwork_url": text_value(row.get("artworkUrl100")),
            "country": country,
        }
        entity = self._entity(
            f"app/{country.lower()}/{app_id}",
            name,
            url=url,
            summary=description,
            labels=[genre] if genre else None,
            identifiers={"itunes_id": str(app_id), "store_country": country},
            attributes=record,
        )
        return record, entity

    async def _podcast_episodes(self, opts: ItunesEpisodesOptions) -> AdapterResult:
        result = await self._get(
            "https://itunes.apple.com/lookup",
            params={
                "id": opts.podcast_id,
                "entity": "podcastEpisode",
                "country": opts.country,
                "limit": opts.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        show: dict[str, JsonValue] | None = None
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        rows = _result_rows(result, "iTunes podcast")
        for row in rows:
            kind = text_value(row.get("kind"))
            if int_value(row.get("collectionId")) != opts.podcast_id:
                continue
            if kind == "podcast":
                show = row
                continue
            episode_id = int_value(row.get("trackId"))
            name = text_value(row.get("trackName"))
            if kind != "podcast-episode" or episode_id is None or name is None:
                skipped += 1
                continue
            url = _text(row, "trackViewUrl", "episodeUrl")
            description = text_value(row.get("description"))
            record: dict[str, JsonValue] = {
                "id": episode_id,
                "name": name,
                "podcast_id": int_value(row.get("collectionId")),
                "podcast_name": text_value(row.get("collectionName")),
                "publisher": text_value(row.get("artistName"))
                or (text_value(show.get("artistName")) if show else None),
                "guid": text_value(row.get("episodeGuid")),
                "released_at": text_value(row.get("releaseDate")),
                "duration_ms": int_value(row.get("trackTimeMillis")),
                "description": description,
                "url": url,
                "audio_url": text_value(row.get("episodeUrl")),
                "country": opts.country,
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"episode/{opts.country.lower()}/{episode_id}",
                    name,
                    url=url,
                    summary=description,
                    identifiers={"itunes_id": str(episode_id), "store_country": opts.country},
                    attributes=record,
                )
            )
        if show is None and not records:
            raise ResourceNotFound(
                f"No podcast with ID {opts.podcast_id} in the {opts.country} store"
            )
        podcast: dict[str, JsonValue] = {
            "id": opts.podcast_id,
            "name": text_value(show.get("collectionName")) if show else None,
            "publisher": text_value(show.get("artistName")) if show else None,
            "url": text_value(show.get("collectionViewUrl")) if show else None,
            "episode_count": int_value(show.get("trackCount")) if show else None,
        }
        return self._keyed(
            "episodes",
            records,
            primitives,
            result,
            opts.country,
            extra={
                "podcast": podcast,
                **unread_note(skipped, skipped + len(records), context="the podcast"),
            },
        )

    def _keyed(
        self,
        key: str,
        records: list[dict[str, JsonValue]],
        primitives: list[Primitive],
        result: HttpResult,
        country: str,
        *,
        extra: dict[str, JsonValue] | None = None,
    ) -> AdapterResult:
        data: dict[str, JsonValue] = {
            key: cast(JsonValue, records),
            "count": len(primitives),
            "store_country": country,
        }
        if extra:
            data.update(extra)
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            license=self.license_text,
            attribution=self.attribution_text,
        )


class MusicBrainzSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=5, ge=1, le=25)


class MusicBrainzReleaseSearchOptions(BaseModel, extra="forbid"):
    artist: str = Field(min_length=1, max_length=120)
    album: str = Field(min_length=1, max_length=120)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    limit: int = Field(default=10, ge=1, le=25)

    @model_validator(mode="after")
    def _normalise(self) -> MusicBrainzReleaseSearchOptions:
        self.artist = self.artist.strip()
        self.album = self.album.strip()
        if not self.artist or not self.album:
            raise ValueError("artist and album must not be blank")
        if self.country is not None:
            if not self.country.isascii() or not self.country.isalpha():
                raise ValueError("country must be a two-letter MusicBrainz release country code")
            self.country = self.country.upper()
        return self


_MBID_PATTERN = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


class MusicBrainzReleaseGetOptions(BaseModel, extra="forbid"):
    mbid: str = Field(min_length=36, max_length=36)

    @model_validator(mode="after")
    def _normalise(self) -> MusicBrainzReleaseGetOptions:
        self.mbid = self.mbid.strip().lower()
        if not _MBID_PATTERN.match(self.mbid):
            raise ValueError("mbid must be a MusicBrainz release UUID")
        return self


_RELEASE_INCLUDES = "artist-credits+recordings+labels+isrcs+release-groups"
_DATE_PRECISION = (
    (re.compile(r"^\d{4}$"), "year"),
    (re.compile(r"^\d{4}-\d{2}$"), "month"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "day"),
)


def _mb_date(value: JsonValue | None) -> tuple[str | None, str | None]:
    """The date exactly as MusicBrainz states it, with the precision it states."""
    text = text_value(value)
    if text is None:
        return None, None
    for pattern, precision in _DATE_PRECISION:
        if pattern.match(text):
            return text, precision
    return text, None


def _mb_object(value: JsonValue | None) -> dict[str, JsonValue] | None:
    return value if isinstance(value, dict) else None


def _mb_rows(value: JsonValue | None) -> list[dict[str, JsonValue]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _mb_credit(value: JsonValue | None) -> tuple[str | None, list[JsonValue]]:
    """Credited names joined with their join phrases, plus the credited artists."""
    credit = ""
    artists: list[JsonValue] = []
    for part in _mb_rows(value):
        artist = _mb_object(part.get("artist"))
        credited = _text(part, "name")
        canonical = _text(artist, "name")
        join = part.get("joinphrase")
        credit += (credited or canonical or "") + (join if isinstance(join, str) else "")
        artists.append(
            {
                "mbid": _text(artist, "id"),
                "name": canonical,
                "credited_as": credited,
                "join_phrase": join if isinstance(join, str) and join else None,
            }
        )
    return (credit.strip() or None), artists


def _mb_events(value: JsonValue | None) -> list[JsonValue]:
    events: list[JsonValue] = []
    for event in _mb_rows(value):
        date, precision = _mb_date(event.get("date"))
        area = _mb_object(event.get("area"))
        codes = area.get("iso-3166-1-codes") if area else None
        first = codes[0] if isinstance(codes, list) and codes else None
        events.append(
            {
                "date": date,
                "date_precision": precision,
                "country_code": first if isinstance(first, str) else None,
                "area": _text(area, "name"),
            }
        )
    return events


def _mb_release_core(row: dict[str, JsonValue], mbid: str) -> dict[str, JsonValue]:
    """Edition fields shared by a search row and a release lookup."""
    credit, artists = _mb_credit(row.get("artist-credit"))
    date, precision = _mb_date(row.get("date"))
    group = _mb_object(row.get("release-group"))
    group_types = group.get("secondary-types") if group else None
    group_first, group_first_precision = _mb_date(
        group.get("first-release-date") if group else None
    )
    language = _mb_object(row.get("text-representation"))
    labels: list[JsonValue] = []
    for info in _mb_rows(row.get("label-info")):
        label = _mb_object(info.get("label"))
        catalog = _text(info, "catalog-number")
        if label is None and catalog is None:
            continue
        labels.append(
            {"name": _text(label, "name"), "mbid": _text(label, "id"), "catalog_number": catalog}
        )
    formats = [fmt for fmt in (_text(m, "format") for m in _mb_rows(row.get("media"))) if fmt]
    return {
        "mbid": mbid,
        "url": f"https://musicbrainz.org/release/{mbid}",
        "title": text_value(row.get("title")),
        "disambiguation": text_value(row.get("disambiguation")),
        "artist_credit": credit,
        "artists": cast(JsonValue, artists),
        "status": text_value(row.get("status")),
        "date": date,
        "date_precision": precision,
        "country": text_value(row.get("country")),
        "release_events": cast(JsonValue, _mb_events(row.get("release-events"))),
        "barcode": text_value(row.get("barcode")),
        "asin": text_value(row.get("asin")),
        "packaging": text_value(row.get("packaging")),
        "language": _text(language, "language"),
        "script": _text(language, "script"),
        "labels": cast(JsonValue, labels),
        "formats": cast(JsonValue, formats),
        "release_group": {
            "mbid": _text(group, "id"),
            "title": _text(group, "title"),
            "primary_type": _text(group, "primary-type"),
            "secondary_types": [t for t in group_types if isinstance(t, str)]
            if isinstance(group_types, list)
            else [],
            "first_release_date": group_first,
            "first_release_date_precision": group_first_precision,
        },
    }


def _mb_track_context(release: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Release fields repeated on every track so each track record stands alone."""
    group = release["release_group"]
    return {
        "release_mbid": release["mbid"],
        "release_url": release["url"],
        "release_title": release["title"],
        "release_disambiguation": release["disambiguation"],
        "release_artist_credit": release["artist_credit"],
        "release_status": release["status"],
        "release_date": release["date"],
        "release_date_precision": release["date_precision"],
        "release_country": release["country"],
        "release_barcode": release["barcode"],
        "release_group_mbid": group.get("mbid") if isinstance(group, dict) else None,
    }


def _mb_length(value: JsonValue | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _mb_track(
    track: dict[str, JsonValue],
    disc: dict[str, JsonValue],
    disc_position: int,
    index: int,
) -> dict[str, JsonValue]:
    recording = _mb_object(track.get("recording"))
    credit, artists = _mb_credit(
        track.get("artist-credit") or (recording.get("artist-credit") if recording else None)
    )
    isrcs = recording.get("isrcs") if recording else None
    track_ms = _mb_length(track.get("length"))
    recording_ms = _mb_length(recording.get("length") if recording else None)
    return {
        "track_index": index,
        "disc_position": disc_position,
        "disc_format": text_value(disc.get("format")),
        "disc_title": text_value(disc.get("title")),
        "track_position": int_value(track.get("position")),
        "track_number": text_value(track.get("number")),
        "title": _text(track, "title") or _text(recording, "title"),
        "track_mbid": text_value(track.get("id")),
        "recording_mbid": _text(recording, "id"),
        "artist_credit": credit,
        "artists": cast(JsonValue, artists),
        "isrcs": [i for i in isrcs if isinstance(i, str)] if isinstance(isrcs, list) else [],
        "duration_ms": track_ms,
        "recording_duration_ms": recording_ms,
        "duration_status": (
            "track_length"
            if track_ms is not None
            else "recording_length_only"
            if recording_ms is not None
            else "missing"
        ),
    }


def _mb_group_mbid(record: dict[str, JsonValue]) -> str | None:
    group = record.get("release_group")
    return text_value(group.get("mbid")) if isinstance(group, dict) else None


def _mb_primary_type(record: dict[str, JsonValue]) -> str | None:
    group = record.get("release_group")
    return text_value(group.get("primary_type")) if isinstance(group, dict) else None


def _mb_phrase(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class MusicBrainzAdapter(_EntitySearchAdapter):
    provider_id = "musicbrainz"
    display_name = "MusicBrainz"
    description_text = "Music artist lookup over the MusicBrainz web service."
    homepage_url = "https://musicbrainz.org"
    license_text = "MusicBrainz core data CC0; API fair-use requires an identifying User-Agent"
    attribution_text = "MusicBrainz (musicbrainz.org)"
    capability_id = "artists.search"
    capability_summary = "Search music artists by name; returns MBID, area, type and score."
    hosts = MUSICBRAINZ_HOSTS
    options_model = MusicBrainzSearchOptions
    data_key = "artists"
    entity_type = "artist"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(MusicBrainzSearchOptions, options)
        result = await self._get(
            "https://musicbrainz.org/ws/2/artist",
            params={"query": opts.query, "fmt": "json", "limit": opts.limit},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="MusicBrainz response")
        items = as_list(body.get("artists"), context="MusicBrainz artists")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="MusicBrainz artist")
            mbid = text_value(row.get("id"))
            name = text_value(row.get("name"))
            if mbid is None or name is None:
                skipped += 1
                continue
            area = as_object(row.get("area")) if row.get("area") else None
            raw_tags = row.get("tags")
            record: dict[str, JsonValue] = {
                "mbid": mbid,
                "name": name,
                "disambiguation": text_value(row.get("disambiguation")),
                "score": int_value(row.get("score")),
                "artist_type": text_value(row.get("type")),
                "country": text_value(row.get("country")) or text_value(area.get("name"))
                if area
                else text_value(row.get("country")),
                "tags": cast(
                    JsonValue,
                    [
                        str(tag["name"])
                        for tag in (raw_tags if isinstance(raw_tags, list) else [])
                        if isinstance(tag, dict) and "name" in tag
                    ],
                ),
                "url": f"https://musicbrainz.org/artist/{mbid}",
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"artist/{mbid}",
                    name,
                    url=f"https://musicbrainz.org/artist/{mbid}",
                    summary=text_value(row.get("disambiguation")),
                    labels=cast(list[str], record["tags"]),
                    identifiers={"mbid": mbid},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )

    def describe(self) -> ProviderDescriptor:
        base = super().describe()
        return base.model_copy(
            update={
                "capabilities": (
                    *base.capabilities,
                    CapabilityDescriptor(
                        id="releases.search",
                        summary=(
                            "Search album editions by artist and album title, optionally in one "
                            "release country; one row per edition with MBID, date at stated "
                            "precision, country, status, barcode, label, format and track count."
                        ),
                        input_model=MusicBrainzReleaseSearchOptions,
                    ),
                    CapabilityDescriptor(
                        id="releases.get",
                        summary=(
                            "Fetch one album edition by exact release MBID: artist credits, "
                            "release date at stated precision, discs, and one record per track "
                            "with title, position, identifiers and duration in ms."
                        ),
                        input_model=MusicBrainzReleaseGetOptions,
                    ),
                )
            }
        )

    def primitive_capabilities(self) -> set[str]:
        return {self.capability_id, "releases.search", "releases.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "releases.search":
            return await self._releases_search(cast(MusicBrainzReleaseSearchOptions, options))
        if capability_id == "releases.get":
            return await self._releases_get(cast(MusicBrainzReleaseGetOptions, options))
        return await super().execute(capability_id, options, request_id=request_id)

    def _release_entity(self, record: dict[str, JsonValue]) -> Entity:
        mbid = str(record["mbid"])
        title = str(record["title"])
        return Entity(
            id=primitive_id(self.provider_id, f"release/{mbid}"),
            provider=self.provider_id,
            title=title,
            name=title,
            url=str(record["url"]),
            summary=text_value(record.get("disambiguation")),
            labels=[
                label
                for label in (text_value(record.get("status")), _mb_primary_type(record))
                if label
            ],
            entity_type="release",
            identifiers={
                key: value
                for key, value in (
                    ("mbid", mbid),
                    ("barcode", text_value(record.get("barcode"))),
                    ("release_group_mbid", _mb_group_mbid(record)),
                )
                if value
            },
            attributes=record,
        )

    async def _releases_search(self, opts: MusicBrainzReleaseSearchOptions) -> AdapterResult:
        query = f"artist:{_mb_phrase(opts.artist)} AND release:{_mb_phrase(opts.album)}"
        if opts.country:
            query += f" AND country:{opts.country}"
        result = await self._get(
            "https://musicbrainz.org/ws/2/release",
            params={"query": query, "fmt": "json", "limit": opts.limit},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="MusicBrainz response")
        rows = as_list(body.get("releases"), context="MusicBrainz releases")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        seen: set[str] = set()
        skipped = 0
        for item in rows:
            row = as_object(item, context="MusicBrainz release")
            mbid = text_value(row.get("id"))
            if mbid is None or text_value(row.get("title")) is None:
                skipped += 1
                continue
            if mbid in seen:
                continue
            seen.add(mbid)
            record = _mb_release_core(row, mbid)
            record["score"] = int_value(row.get("score"))
            record["track_count"] = int_value(row.get("track-count"))
            records.append(record)
            primitives.append(self._release_entity(record))
        total = int_value(body.get("count"))
        return self._keyed_releases(
            "releases",
            records,
            primitives,
            result,
            {
                "query": query,
                "total_matches": total,
                "truncated": (total or 0) > len(records),
                **unread_note(skipped, len(rows), context="MusicBrainz releases"),
            },
        )

    async def _releases_get(self, opts: MusicBrainzReleaseGetOptions) -> AdapterResult:
        result = await self._get(
            f"https://musicbrainz.org/ws/2/release/{opts.mbid}",
            params={"inc": _RELEASE_INCLUDES, "fmt": "json"},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"No MusicBrainz release with MBID {opts.mbid}")
        ensure_success(result, provider=self.provider_id)
        row = as_object(result.json(), context="MusicBrainz release")
        mbid = text_value(row.get("id"))
        if mbid is None or text_value(row.get("title")) is None:
            raise UpstreamError("MusicBrainz release response has no id or title")
        release = _mb_release_core(row, mbid)
        if mbid != opts.mbid:
            release["requested_mbid"] = opts.mbid
        shared = _mb_track_context(release)
        media: list[JsonValue] = []
        tracks: list[dict[str, JsonValue]] = []
        upstream_total = 0
        discs = as_list(row.get("media"), context="MusicBrainz release media")
        for disc_index, disc in enumerate(_mb_rows(cast(JsonValue, discs)), start=1):
            listed = _mb_rows(disc.get("tracks"))
            declared = int_value(disc.get("track-count"))
            upstream_total += declared if declared is not None else len(listed)
            disc_position = int_value(disc.get("position")) or disc_index
            media.append(
                {
                    "position": disc_position,
                    "format": text_value(disc.get("format")),
                    "title": text_value(disc.get("title")),
                    "track_count": declared,
                    "tracks_listed": len(listed),
                }
            )
            for track in listed:
                tracks.append(shared | _mb_track(track, disc, disc_position, len(tracks) + 1))
        with_duration = sum(1 for t in tracks if t["duration_ms"] is not None)
        release["track_count"] = upstream_total
        release["tracks_listed"] = len(tracks)
        release["tracks_complete"] = bool(tracks) and len(tracks) == upstream_total
        release["tracks_without_track_duration"] = len(tracks) - with_duration
        release["total_duration_ms"] = (
            sum(cast(int, t["duration_ms"]) for t in tracks)
            if tracks and with_duration == len(tracks) == upstream_total
            else None
        )
        release["media"] = media
        primitives: list[Primitive] = [self._track_entity(t) for t in tracks]
        if not primitives:
            primitives.append(self._release_entity(release))
        return self._keyed_releases(
            "tracks", tracks, primitives, result, {"release": cast(JsonValue, release)}
        )

    def _track_entity(self, track: dict[str, JsonValue]) -> Entity:
        release = str(track["release_mbid"])
        key = (
            text_value(track.get("track_mbid"))
            or f"{track['disc_position']}-{track['track_position']}"
        )
        title = text_value(track.get("title")) or f"Track {track['track_index']}"
        recording = text_value(track.get("recording_mbid"))
        return Entity(
            id=primitive_id(self.provider_id, f"release/{release}/track/{key}"),
            provider=self.provider_id,
            title=title,
            name=title,
            url=f"https://musicbrainz.org/recording/{recording}"
            if recording
            else str(track["release_url"]),
            entity_type="track",
            identifiers={
                name: value
                for name, value in (
                    ("release_mbid", release),
                    ("track_mbid", text_value(track.get("track_mbid"))),
                    ("recording_mbid", recording),
                )
                if value
            },
            attributes=track,
        )

    def _keyed_releases(
        self,
        key: str,
        records: list[dict[str, JsonValue]],
        primitives: list[Primitive],
        result: HttpResult,
        extra: dict[str, JsonValue],
    ) -> AdapterResult:
        data: dict[str, JsonValue] = {
            key: cast(JsonValue, records),
            "count": len(primitives),
        }
        data.update(extra)
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            license=self.license_text,
            attribution=self.attribution_text,
        )


class RadioSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=5, ge=1, le=25)
    order: Literal["votes", "name", "clickcount"] = "votes"


class RadioBrowserAdapter(_EntitySearchAdapter):
    provider_id = "radio-browser"
    display_name = "radio-browser.info"
    description_text = "Community internet-radio station directory via the radio-browser API."
    homepage_url = "https://www.radio-browser.info"
    license_text = "Community data under CC BY 4.0 per radio-browser.info"
    attribution_text = "radio-browser.info community"
    capability_id = "stations.search"
    capability_summary = "Search internet radio stations by name; streams, tags, country, votes."
    hosts = RADIO_BROWSER_HOSTS
    options_model = RadioSearchOptions
    data_key = "stations"
    entity_type = "radio_station"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(RadioSearchOptions, options)
        result = await self._get(
            "https://de1.api.radio-browser.info/json/stations/search",
            params={
                "name": opts.query,
                "limit": opts.limit,
                "order": opts.order,
                "reverse": opts.order != "name",
                "hidebroken": True,
            },
        )
        ensure_success(result, provider=self.provider_id)
        items = as_list(result.json(), context="radio-browser response")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="radio-browser station")
            station_id = text_value(row.get("stationuuid"))
            name = text_value(row.get("name"))
            if station_id is None or name is None:
                skipped += 1
                continue
            tags = [t.strip() for t in (text_value(row.get("tags")) or "").split(",") if t.strip()]
            record: dict[str, JsonValue] = {
                "stationuuid": station_id,
                "name": name,
                "stream_url": text_value(row.get("url_resolved")) or text_value(row.get("url")),
                "homepage": text_value(row.get("homepage")),
                "country": text_value(row.get("country")),
                "country_code": text_value(row.get("countrycode")),
                "language": text_value(row.get("language")),
                "codec": text_value(row.get("codec")),
                "bitrate": int_value(row.get("bitrate")),
                "votes": int_value(row.get("votes")),
                "tags": cast(JsonValue, tags),
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"station/{station_id}",
                    name,
                    url=text_value(row.get("homepage")),
                    labels=tags[:8],
                    identifiers={"stationuuid": station_id},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )


class DeezerSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=5, ge=1, le=25)


class DeezerAdapter(_EntitySearchAdapter):
    provider_id = "deezer"
    display_name = "Deezer"
    description_text = "Music track search over the Deezer public API."
    homepage_url = "https://developers.deezer.com/api"
    license_text = "Deezer Public API, free for non-commercial use under Deezer developer terms"
    attribution_text = "Deezer"
    capability_id = "tracks.search"
    capability_summary = "Search music tracks by query; artist, album, duration, preview."
    hosts = DEEZER_HOSTS
    options_model = DeezerSearchOptions
    data_key = "tracks"
    entity_type = "music_track"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(DeezerSearchOptions, options)
        result = await self._get(
            "https://api.deezer.com/search", params={"q": opts.query, "limit": opts.limit}
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Deezer response")
        items = as_list(body.get("data"), context="Deezer data")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="Deezer track")
            track_id = int_value(row.get("id"))
            title = text_value(row.get("title"))
            if track_id is None or title is None:
                skipped += 1
                continue
            artist = as_object(row.get("artist")) if row.get("artist") else None
            album = as_object(row.get("album")) if row.get("album") else None
            record: dict[str, JsonValue] = {
                "id": track_id,
                "title": title,
                "artist": text_value(artist.get("name")) if artist else None,
                "album": text_value(album.get("title")) if album else None,
                "duration_seconds": int_value(row.get("duration")),
                "explicit": row.get("explicit_lyrics"),
                "rank": int_value(row.get("rank")),
                "url": text_value(row.get("link")),
                "preview_url": text_value(row.get("preview")),
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"track/{track_id}",
                    title,
                    url=text_value(row.get("link")),
                    summary=text_value(artist.get("name")) if artist else None,
                    labels=[str(record["artist"])] if record["artist"] else None,
                    identifiers={"deezer_track_id": str(track_id)},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )


class MlbTeamsOptions(BaseModel, extra="forbid"):
    query: str | None = Field(default=None, min_length=1, max_length=80)
    season: int | None = Field(default=None, ge=1876, le=2100)


class MlbStatsAdapter(_EntitySearchAdapter):
    provider_id = "mlb-stats"
    display_name = "MLB Stats API"
    description_text = "Major League Baseball teams and metadata from the public MLB Stats API."
    homepage_url = "https://statsapi.mlb.com"
    license_text = "Unofficial public MLB Stats API; MLB data (c) Major League Baseball"
    attribution_text = "MLB Stats API / Major League Baseball"
    capability_id = "teams.search"
    capability_summary = "Search MLB teams by name for a season; league, division, venue."
    hosts = MLB_HOSTS
    options_model = MlbTeamsOptions
    data_key = "teams"
    entity_type = "sports_team"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(MlbTeamsOptions, options)
        params: dict[str, str | int | float | bool | None] = {"sportId": 1}
        if opts.season is not None:
            params["season"] = opts.season
        result = await self._get("https://statsapi.mlb.com/api/v1/teams", params=params)
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="MLB response")
        items = as_list(body.get("teams"), context="MLB teams")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="MLB team")
            team_id = int_value(row.get("id"))
            name = text_value(row.get("name"))
            if team_id is None or name is None:
                skipped += 1
                continue
            query = (opts.query or "").lower()
            if query and not _contains(
                query,
                name,
                text_value(row.get("teamName")),
                text_value(row.get("franchiseName")),
                text_value(row.get("locationName")),
                text_value(row.get("abbreviation")),
            ):
                continue
            league = as_object(row.get("league")) if row.get("league") else None
            division = as_object(row.get("division")) if row.get("division") else None
            venue = as_object(row.get("venue")) if row.get("venue") else None
            record: dict[str, JsonValue] = {
                "id": team_id,
                "name": name,
                "team_name": text_value(row.get("teamName")),
                "abbreviation": text_value(row.get("abbreviation")),
                "location": text_value(row.get("locationName")),
                "league": text_value(league.get("name")) if league else None,
                "division": text_value(division.get("name")) if division else None,
                "venue": text_value(venue.get("name")) if venue else None,
                "first_year_of_play": text_value(row.get("firstYearOfPlay")),
                "season": opts.season,
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"team/{team_id}",
                    name,
                    url="https://www.mlb.com/team",
                    labels=[str(record["division"])] if record["division"] else None,
                    identifiers={"mlb_team_id": str(team_id)},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )


class NhlTeamsOptions(BaseModel, extra="forbid"):
    query: str | None = Field(default=None, min_length=1, max_length=80)


class NhlAdapter(_EntitySearchAdapter):
    provider_id = "nhl"
    display_name = "NHL Stats API"
    description_text = "National Hockey League team directory from the public NHL stats service."
    homepage_url = "https://api.nhle.com"
    license_text = "Unofficial public NHL API; data (c) National Hockey League"
    attribution_text = "NHL Stats API / National Hockey League"
    capability_id = "teams.search"
    capability_summary = "Search NHL teams by name; returns abbreviation, franchise and ids."
    hosts = NHL_HOSTS
    options_model = NhlTeamsOptions
    data_key = "teams"
    entity_type = "sports_team"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(NhlTeamsOptions, options)
        result = await self._get("https://api.nhle.com/stats/rest/en/team")
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="NHL response")
        items = as_list(body.get("data"), context="NHL teams")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="NHL team")
            team_id = int_value(row.get("id"))
            name = _text(row, "fullName", "commonName", "fullNameRaw")
            if team_id is None or name is None:
                skipped += 1
                continue
            query = (opts.query or "").lower()
            if query and not _contains(
                query, name, text_value(row.get("commonName")), text_value(row.get("triCode"))
            ):
                continue
            record: dict[str, JsonValue] = {
                "id": team_id,
                "name": name,
                "common_name": text_value(row.get("commonName")),
                "abbreviation": text_value(row.get("triCode")),
                "franchise_id": int_value(row.get("franchiseId")),
                "league_id": int_value(row.get("leagueId")),
                "url": "https://www.nhl.com/team",
            }
            records.append(record)
            primitives.append(
                self._entity(
                    f"team/{team_id}",
                    name,
                    identifiers={"nhl_team_id": str(team_id)},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )


class OpenLigaOptions(BaseModel, extra="forbid"):
    league: Literal["bl1", "bl2", "bl3"] = "bl1"
    season: int | None = Field(default=None, ge=2002, le=2100)
    matchday: int | None = Field(default=None, ge=1, le=38)

    @model_validator(mode="after")
    def _paired_season_matchday(self) -> OpenLigaOptions:
        if (self.season is None) != (self.matchday is None):
            raise ValueError("season and matchday must be provided together")
        return self


class OpenLigaAdapter(_AdapterBase):
    provider_id = "openliga"
    display_name = "OpenLigaDB"
    description_text = "German football league results and fixtures from OpenLigaDB."
    homepage_url = "https://www.openligadb.de"
    license_text = "OpenLigaDB open data API (openligadb.de)"
    attribution_text = "OpenLigaDB"
    capability_id = "matches.matchday"
    capability_summary = "Football matches for a league matchday: scores, kickoff, venue."
    hosts = OPENLIGA_HOSTS
    options_model = OpenLigaOptions
    data_key = "matches"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(OpenLigaOptions, options)
        if opts.season is not None and opts.matchday is not None:
            url = f"https://api.openligadb.de/getmatchdata/{opts.league}/{opts.season}/{opts.matchday}"
        else:
            url = f"https://api.openligadb.de/getmatchdata/{opts.league}"
        result = await self._get(url)
        ensure_success(result, provider=self.provider_id)
        items = as_list(result.json(), context="OpenLigaDB response")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in items:
            row = as_object(item, context="OpenLigaDB match")
            match_id = int_value(row.get("matchID"))
            home = as_object(row.get("team1")).get("teamName") if row.get("team1") else None
            away = as_object(row.get("team2")).get("teamName") if row.get("team2") else None
            if match_id is None or home is None or away is None:
                skipped += 1
                continue
            results = as_list(row.get("matchResults"), context="matchResults")
            final = next(
                (r for r in results if as_object(r).get("resultTypeID") == 2), None
            ) or next((r for r in results if as_object(r).get("resultName")), None)
            score = as_object(final) if final else None
            location = as_object(row.get("location")) if row.get("location") else None
            group = as_object(row.get("group")) if row.get("group") else None
            record: dict[str, JsonValue] = {
                "match_id": match_id,
                "home_team": text_value(home),
                "away_team": text_value(away),
                "kickoff_utc": text_value(row.get("matchDateTimeUTC"))
                or text_value(row.get("matchDateTime")),
                "score_home": int_value(score.get("pointsTeam1")) if score else None,
                "score_away": int_value(score.get("pointsTeam2")) if score else None,
                "matchday": int_value(group.get("groupOrderID")) if group else None,
                "group_name": text_value(group.get("groupName")) if group else None,
                "league": text_value(row.get("leagueName")),
                "finished": row.get("matchIsFinished"),
                "stadium": text_value(location.get("locationStadium")) if location else None,
                "city": text_value(location.get("locationCity")) if location else None,
            }
            records.append(record)
            primitives.append(
                Event(
                    id=primitive_id(self.provider_id, f"match/{match_id}"),
                    provider=self.provider_id,
                    title=f"{record['home_team']} vs {record['away_team']}",
                    name=f"{record['home_team']} vs {record['away_team']}",
                    start_at=parse_datetime(
                        text_value(row.get("matchDateTimeUTC"))
                        or text_value(row.get("matchDateTime"))
                    ),
                    location=_text(location, "locationStadium", "locationCity"),
                    organizer=text_value(row.get("leagueName")),
                    identifiers={"openliga_match_id": str(match_id)},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra=unread_note(skipped, len(items), context=self.display_name),
        )


class ChessPlayerOptions(BaseModel, extra="forbid"):
    username: str = Field(min_length=2, max_length=30, pattern=r"^[A-Za-z0-9_-]+$")


class ChessAdapter(_AdapterBase):
    provider_id = "chess"
    display_name = "Chess.com"
    description_text = "Public player profiles from the Chess.com Published-Data API."
    homepage_url = "https://www.chess.com"
    license_text = "Chess.com Published-Data API terms; public profile data"
    attribution_text = "Chess.com"
    capability_id = "players.get"
    capability_summary = "Get a Chess.com player profile; name, title, country, followers."
    hosts = CHESS_HOSTS
    options_model = ChessPlayerOptions
    data_key = "profile"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(ChessPlayerOptions, options)
        username = opts.username.lower()
        result = await self._get(f"https://api.chess.com/pub/player/{quote(username, safe='')}")
        if result.status_code == 404:
            raise ResourceNotFound(f"Chess.com player '{opts.username}' not found")
        ensure_success(result, provider=self.provider_id)
        row = as_object(result.json(), context="Chess.com response")
        if not row.get("url") and not row.get("player_id"):
            raise UpstreamError("Chess.com sent a profile that could not be read")
        name = text_value(row.get("name")) or username
        record: dict[str, JsonValue] = {
            "username": username,
            "name": name,
            "title": text_value(row.get("title")),
            "country": text_value(row.get("country")),
            "location": text_value(row.get("location")),
            "followers": int_value(row.get("followers")),
            "league": text_value(row.get("league")),
            "status": text_value(row.get("status")),
            "joined": int_value(row.get("joined")),
            "last_online": int_value(row.get("last_online")),
            "player_id": int_value(row.get("player_id")),
            "url": text_value(row.get("url")),
            "avatar": text_value(row.get("avatar")),
        }
        primitive = Person(
            id=primitive_id(self.provider_id, f"player/{username}"),
            provider=self.provider_id,
            title=name,
            name=name,
            url=text_value(row.get("url")),
            roles=[str(record["title"])] if record["title"] else [],
            identifiers={"chess_username": username},
            attributes=record,
        )
        return self._finish([record], [primitive], result.url, result.status_code)


class F1StandingsOptions(BaseModel, extra="forbid"):
    season: str = Field(pattern=r"^(19|20)\d{2}$")
    limit: int = Field(default=20, ge=1, le=30)


class JolpicaF1Adapter(_AdapterBase):
    provider_id = "jolpica-f1"
    display_name = "Jolpica F1 (Ergast)"
    description_text = "Formula 1 driver standings via the Jolpica Ergast-compatible API."
    homepage_url = "https://jolpi.ca"
    license_text = "Ergast-compatible data as published by Jolpica; FIA timing data (c) Formula One"
    attribution_text = "Jolpica F1 / ergast"
    capability_id = "drivers.standings"
    capability_summary = "Formula 1 driver standings for a season; position, points, wins, team."
    hosts = JOLPICA_HOSTS
    options_model = F1StandingsOptions
    data_key = "standings"

    async def _run(self, options: BaseModel) -> AdapterResult:
        opts = cast(F1StandingsOptions, options)
        result = await self._get(
            f"https://api.jolpi.ca/ergast/f1/{opts.season}/driverstandings/",
            params={"limit": opts.limit, "offset": 0},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Jolpica response")
        mr_data = as_object(body.get("MRData"), context="MRData")
        table = as_object(mr_data.get("StandingsTable"), context="StandingsTable")
        lists = as_list(table.get("StandingsLists"), context="StandingsLists")
        standings_rows: list[JsonValue] = []
        season_label = ""
        if lists:
            first = as_object(lists[0], context="StandingsList")
            season_label = text_value(first.get("season")) or opts.season
            standings_rows = as_list(first.get("DriverStandings"), context="DriverStandings")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        skipped = 0
        for item in standings_rows:
            row = as_object(item, context="DriverStanding")
            driver = as_object(row.get("Driver")) if row.get("Driver") else None
            driver_id = text_value(driver.get("driverId")) if driver else None
            family = text_value(driver.get("familyName")) if driver else None
            given = text_value(driver.get("givenName")) if driver else None
            if driver_id is None or family is None:
                skipped += 1
                continue
            constructors = as_list(row.get("Constructors"), context="Constructors")
            team = text_value(as_object(constructors[0]).get("name")) if constructors else None
            record: dict[str, JsonValue] = {
                "position": int_value(row.get("position")),
                "position_text": text_value(row.get("positionText")),
                "points": number_value(row.get("points")),
                "wins": int_value(row.get("wins")),
                "driver_id": driver_id,
                "given_name": given,
                "family_name": family,
                "nationality": text_value(driver.get("nationality")) if driver else None,
                "date_of_birth": text_value(driver.get("dateOfBirth")) if driver else None,
                "team": team,
                "url": text_value(driver.get("url")) if driver else None,
            }
            records.append(record)
            primitives.append(
                Person(
                    id=primitive_id(self.provider_id, f"driver/{driver_id}"),
                    provider=self.provider_id,
                    title=f"{given or ''} {family}".strip(),
                    name=f"{given or ''} {family}".strip(),
                    given_name=given,
                    family_name=family,
                    roles=["formula-one-driver"],
                    affiliations=[team] if team else [],
                    url=text_value(driver.get("url")) if driver else None,
                    identifiers={"ergast_driver_id": driver_id},
                    attributes=record,
                )
            )
        return self._finish(
            records,
            primitives,
            result.url,
            result.status_code,
            extra={
                "season": season_label,
                **unread_note(skipped, len(standings_rows), context=self.display_name),
            },
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        TvMazeAdapter(http),
        ItunesAdapter(http),
        MusicBrainzAdapter(http),
        RadioBrowserAdapter(http),
        DeezerAdapter(http),
        MlbStatsAdapter(http),
        NhlAdapter(http),
        OpenLigaAdapter(http),
        ChessAdapter(http),
        JolpicaF1Adapter(http),
    ]
