from __future__ import annotations

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Annotated, Self, cast
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_allowed_url, ensure_success
from pergamon.primitive_utils import as_dict, parse_datetime, stable_id
from pergamon.primitive_utils import as_list as optional_list
from pergamon.primitives import Dataset, Distribution, Document, Entity, Place, Primitive
from pergamon.providers.base import EmptyOptions, SourceAdapter
from pergamon.providers.utils import as_list, as_object, named_rows, optional_int

ArcGISField = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")]


class ArcGISQueryOptions(BaseModel):
    service_url: str = Field(min_length=12, max_length=500)
    layer_id: int = Field(default=0, ge=0, le=100)
    where: str = Field(
        default="1=1",
        min_length=1,
        max_length=2_000,
        description="A condition on field names, such as UNITS > 100 AND CITY = 'RENO'.",
    )
    out_fields: str = Field(default="*", min_length=1, max_length=2_000)
    group_by: list[ArcGISField] | None = Field(
        default=None,
        min_length=1,
        max_length=5,
        description=(
            'Count features by the values of these fields, such as ["OWNER"], largest count '
            "first. The answer then has groups with these fields and row_count."
        ),
    )
    sum_fields: list[ArcGISField] = Field(
        default_factory=list,
        max_length=3,
        description="With group_by, number fields to add up. Each comes back as sum_FIELD.",
    )
    order_by: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z_][A-Za-z0-9_.]{0,127}( (ASC|DESC|asc|desc))?$",
        description="One field, with DESC for the largest first. With group_by also row_count.",
    )
    include_total: bool = Field(
        default=False, description="Count every matching feature with one more request."
    )
    limit: int = Field(default=100, ge=1, le=2_000)
    offset: int = Field(default=0, ge=0, le=1_000_000)
    return_geometry: bool = False

    @model_validator(mode="after")
    def check_group(self) -> Self:
        if self.sum_fields and not self.group_by:
            raise ValueError("sum_fields needs group_by")
        if self.group_by and (self.return_geometry or self.out_fields != "*"):
            raise ValueError("With group_by, leave out out_fields and return_geometry")
        return self


class ArcGISSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    start: int = Field(default=1, ge=1, le=1_000)


class FeedReadOptions(BaseModel):
    feed: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    limit: int = Field(default=20, ge=1, le=100)


class PypiReleasesOptions(BaseModel, extra="forbid"):
    # Python project-name rule (PEP 508): ASCII letters/digits, with ., _ and -
    # allowed only between them.
    project: str = Field(pattern=r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$", max_length=100)
    limit: int = Field(default=20, ge=1, le=100)


class OAIRecordsOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    limit: int = Field(default=20, ge=1, le=100)
    metadata_prefix: str = Field(default="oai_dc", pattern=r"^[a-z0-9_-]+$")
    set_spec: str | None = Field(default=None, max_length=200)
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    until_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    resumption_token: str | None = Field(default=None, max_length=500)


class OAIRecordOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    identifier: str = Field(min_length=3, max_length=300)
    metadata_prefix: str = Field(default="oai_dc", pattern=r"^[a-z0-9_-]+$")


class OAISiteOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)


class ArcGISAdapter(SourceAdapter):
    provider_id = "arcgis"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"layers.query", "catalog.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="ArcGIS public GIS layers",
            description=(
                "Query public ArcGIS FeatureServer/MapServer layers and search ArcGIS Online."
            ),
            homepage="https://www.arcgis.com",
            license="Dataset-specific licenses; ArcGIS terms apply",
            attribution="ArcGIS publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="layers.query",
                    summary=(
                        "Query a public ArcGIS FeatureServer or MapServer layer, or count its "
                        "features by the values of a field, such as parcels by owner."
                    ),
                    input_model=ArcGISQueryOptions,
                ),
                CapabilityDescriptor(
                    id="catalog.search",
                    summary="Search ArcGIS Online public datasets.",
                    input_model=ArcGISSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "layers.query":
            return await self._query(cast(ArcGISQueryOptions, options))
        if capability_id == "catalog.search":
            return await self._catalog(cast(ArcGISSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query(self, options: ArcGISQueryOptions) -> AdapterResult:
        parsed = urlsplit(options.service_url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host.endswith(".arcgis.com"):
            raise InvalidOptions("ArcGIS service_url must be an https *.arcgis.com URL")
        if parsed.query or parsed.fragment:
            raise InvalidOptions("ArcGIS service_url must not include query or fragment")
        path = parsed.path.rstrip("/")
        if ".." in path:
            raise InvalidOptions("ArcGIS service_url path is invalid")
        if path.endswith("/query"):
            url = options.service_url
        elif re.search(r"/(?:FeatureServer|MapServer)/\d+$", path):
            url = f"{options.service_url.rstrip('/')}/query"
        else:
            url = f"{options.service_url.rstrip('/')}/{options.layer_id}/query"
        ensure_allowed_url(url, ("*.arcgis.com",))
        if options.group_by:
            return await self._groups(url, options)
        params: dict[str, str | int | float | bool | None] = {
            "where": options.where,
            "outFields": options.out_fields,
            "resultRecordCount": options.limit,
            "resultOffset": options.offset,
            "returnGeometry": str(options.return_geometry).lower(),
            "f": "geojson",
        }
        if options.order_by:
            params["orderByFields"] = options.order_by
        result, payload = await self._layer(url, params)
        features = as_list(payload.get("features"), context="ArcGIS features")
        total: int | None = None
        if options.include_total:
            _, counted = await self._layer(
                url, {"where": options.where, "returnCountOnly": "true", "f": "json"}
            )
            total = optional_int(counted.get("count"))
            if total is None:
                raise UpstreamError("The ArcGIS layer sent no count of its features")
        primitives = [self._feature_primitive(feature) for feature in features]
        return AdapterResult(
            data={
                "type": "FeatureCollection",
                "features": features,
                "count": len(features),
                **({} if total is None else {"total": total}),
            },
            source_urls=[result.url],
            primitives=primitives,
            page=Page(
                next_cursor=str(options.offset + options.limit)
                if len(features) == options.limit
                else None,
                total=total,
            ),
            attribution="ArcGIS publisher",
        )

    async def _layer(
        self, url: str, params: dict[str, str | int | float | bool | None]
    ) -> tuple[HttpResult, dict[str, JsonValue]]:
        """ArcGIS reports a bad field or a private layer inside a normal reply."""
        result = await self._http.get(url, allowed_hosts=("*.arcgis.com",), params=params)
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ArcGIS query")
        if isinstance(error := payload.get("error"), dict):
            details = [str(part) for part in optional_list(error.get("details")) or [] if part]
            reason = " ".join([str(error.get("message") or "no reason given"), *details])
            raise UpstreamError(f"The ArcGIS layer refused the query: {reason[:400]}")
        return result, payload

    async def _groups(self, url: str, options: ArcGISQueryOptions) -> AdapterResult:
        names = list(dict.fromkeys(options.group_by or []))
        # The layer needs a column to count, and the grouped one is always there. A count skips
        # blank cells, so count the object ID, which every layer names on its own page.
        layer_url = url.removesuffix("/query")
        _, layer = await self._layer(layer_url, {"f": "json"})
        fields = [as_dict(raw) or {} for raw in as_list(layer.get("fields"), context="ArcGIS")]
        held = {str(field.get("name")).casefold(): str(field.get("name")) for field in fields}
        key = layer.get("objectIdField") or next(
            (f.get("name") for f in fields if f.get("type") == "esriFieldTypeOID"), None
        )
        if not isinstance(key, str):
            raise UpstreamError("The ArcGIS layer names no object ID, so it cannot be counted")
        sums = list(dict.fromkeys(options.sum_fields))
        if unknown := [name for name in [*names, *sums] if name.casefold() not in held]:
            raise InvalidOptions(
                f"No such field in this layer: {', '.join(unknown)}",
                details={"fields": list(sorted(held.values())[:200])},
            )
        names, sums = ([held[name.casefold()] for name in part] for part in (names, sums))
        statistics = [
            {
                "statisticType": "count",
                "onStatisticField": key,
                "outStatisticFieldName": "row_count",
            }
        ] + [
            {
                "statisticType": "sum",
                "onStatisticField": name,
                "outStatisticFieldName": f"sum_{name}",
            }
            for name in sums
        ]
        result, payload = await self._layer(
            url,
            {
                "where": options.where,
                "groupByFieldsForStatistics": ",".join(names),
                "outStatistics": json.dumps(statistics, separators=(",", ":")),
                "orderByFields": options.order_by or "row_count DESC",
                "resultRecordCount": options.limit,
                "resultOffset": options.offset,
                "f": "json",
            },
        )
        groups: list[JsonValue] = []
        primitives: list[Primitive] = []
        for raw in as_list(payload.get("features"), context="ArcGIS groups"):
            attributes = as_dict((as_dict(raw) or {}).get("attributes")) or {}
            row = {name.casefold(): value for name, value in attributes.items()}
            count = row.get("row_count")
            if not isinstance(count, int) or any(name.casefold() not in row for name in names):
                raise UpstreamError("The ArcGIS layer sent a group without its fields or its count")
            group: dict[str, JsonValue] = {name: row[name.casefold()] for name in names}
            group["row_count"] = count
            for name in sums:
                group[f"sum_{name}"] = row.get(f"sum_{name}".casefold())
            groups.append(group)
            label = ", ".join(str(group[n]) for n in names if group[n] not in (None, "", " "))
            primitives.append(
                Entity(
                    id=stable_id("arcgis", [url, group]),
                    provider="arcgis",
                    title=(title := f"{label[:150] or 'blank'}: {count} features"),
                    name=title,
                    entity_type="arcgis_group",
                    url=layer_url,
                    attributes=group,
                )
            )
        full = len(groups) >= options.limit
        # Some layers send every group and ignore the limit.
        groups, primitives = groups[: options.limit], primitives[: options.limit]
        return AdapterResult(
            data={
                "layer": layer.get("name"),
                "group_by": list(names),
                "groups": groups,
                "count": len(groups),
                "note": (
                    "Each group is a set of features. row_count is the number of features in it."
                ),
            },
            source_urls=[result.url],
            primitives=primitives,
            page=Page(
                next_cursor=str(options.offset + options.limit) if full else None, total=None
            ),
            attribution="ArcGIS publisher",
        )

    @staticmethod
    def _feature_primitive(feature: JsonValue) -> Entity | Place:
        record = as_dict(feature) or {}
        properties = as_dict(record.get("properties")) or {}
        geometry = as_dict(record.get("geometry")) or {}
        feature_id = record.get("id") or properties.get("OBJECTID") or properties.get("objectid")
        title = (
            properties.get("IncidentName")
            or properties.get("NAME")
            or properties.get("Name")
            or properties.get("name")
            or properties.get("title")
        )
        if not title:
            title = next(
                (
                    value
                    for value in properties.values()
                    if isinstance(value, str) and value.strip()
                ),
                str(feature_id or "ArcGIS feature"),
            )
        coordinates = optional_list(geometry.get("coordinates")) or []
        if (
            geometry.get("type") == "Point"
            and len(coordinates) >= 2
            and isinstance(coordinates[0], (int, float))
            and isinstance(coordinates[1], (int, float))
        ):
            return Place(
                id=f"arcgis:{feature_id or title}",
                provider="arcgis",
                title=str(title),
                name=str(title),
                latitude=float(coordinates[1]),
                longitude=float(coordinates[0]),
                place_type="arcgis_feature",
                attributes=dict(properties),
            )
        return Entity(
            id=f"arcgis:{feature_id or title}",
            provider="arcgis",
            title=str(title),
            name=str(title),
            entity_type="arcgis_feature",
            attributes=dict(properties),
        )

    @staticmethod
    def _dataset_primitive(dataset: dict[str, JsonValue]) -> Dataset:
        title = str(dataset.get("title") or "ArcGIS dataset")
        tags = optional_list(dataset.get("tags")) or []
        return Dataset(
            id=f"arcgis:{dataset.get('id') or title}",
            provider="arcgis",
            title=title,
            name=title,
            description=str(dataset.get("snippet")) if dataset.get("snippet") else None,
            url=str(dataset.get("url")) if dataset.get("url") else None,
            publisher=str(dataset.get("owner")) if dataset.get("owner") else None,
            labels=[str(tag) for tag in tags if isinstance(tag, str)],
            attributes=dict(dataset),
        )

    async def _catalog(self, options: ArcGISSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://www.arcgis.com/sharing/rest/search",
            allowed_hosts=("www.arcgis.com",),
            params={
                "q": options.query,
                "f": "json",
                "num": options.limit,
                "start": options.start,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ArcGIS catalog")
        results = as_list(payload.get("results"), context="ArcGIS catalog results")
        total = payload.get("total")
        primitives = [self._dataset_primitive(item) for item in results if isinstance(item, dict)]
        return AdapterResult(
            data={
                "datasets": results,
                "count": len(results),
                "total": total if isinstance(total, int) else None,
            },
            source_urls=[result.url],
            primitives=primitives,
            page=Page(
                next_cursor=str(options.start + options.limit)
                if len(results) == options.limit
                else None,
                total=total if isinstance(total, int) else None,
            ),
            attribution="ArcGIS publisher",
        )


def feed_timestamp(value: str) -> datetime | None:
    """Parse RFC 2822 or ISO feed dates, returning ``None`` when unparseable."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return parse_datetime(value)


def _full_link(link: str | None, base: str) -> str | None:
    """A link of an entry in full. A feed may give it relative to its own address."""
    if not link:
        return None
    if link.lower().startswith("www."):
        return f"https://{link}"
    return _joined(base, link.strip()) or link


def _joined(base: str, link: str) -> str | None:
    """The link in full, or None when it cannot be read as an address."""
    try:
        return urljoin(base, link)
    except ValueError:
        return None


class FeedAdapter(SourceAdapter):
    provider_id = "feeds"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"feeds.list", "feed.read", "pypi.releases"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"feed": sorted(self._settings.feed_sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="RSS and Atom feeds",
            description="Read configured RSS and Atom feeds or a Python project’s PyPI releases.",
            homepage="https://www.rssboard.org/rss-specification",
            license="Feed content terms apply",
            attribution="Feed publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="feeds.list",
                    summary="List configured feed aliases.",
                    input_model=EmptyOptions,
                ),
                CapabilityDescriptor(
                    id="feed.read",
                    summary="Read one configured feed.",
                    input_model=FeedReadOptions,
                ),
                CapabilityDescriptor(
                    id="pypi.releases",
                    summary=(
                        "Recent releases of one Python project from the PyPI release feed. "
                        "Results can include prereleases and yanked uploads."
                    ),
                    input_model=PypiReleasesOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "pypi.releases":
            return await self._pypi_releases(cast(PypiReleasesOptions, options))
        if capability_id == "feeds.list":
            feeds = [
                {"alias": alias, "url": url}
                for alias, url in sorted(self._settings.feed_sites.items())
            ]
            return AdapterResult(
                data={"feeds": feeds},
                source_urls=[],
                primitives=[self._dataset(feed) for feed in feeds],
                attribution="Feed publisher",
            )
        if capability_id != "feed.read":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        feed = cast(FeedReadOptions, options)
        url = self._settings.feed_sites.get(feed.feed)
        if not url:
            raise InvalidOptions(f"Unknown configured feed: {feed.feed}")
        host = urlsplit(url).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured feed URL: {feed.feed}")
        result = await self._http.get(url, allowed_hosts=(host,))
        ensure_success(result, provider=self.provider_id)
        entries = self._parse(result.content, feed.feed, result.url)
        limited = entries[: feed.limit]
        return AdapterResult(
            data={"feed": feed.feed, "entries": limited, "count": len(limited)},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(entries)),
            primitives=[self._document(entry, feed.feed) for entry in limited],
            attribution=f"Feed: {feed.feed}",
        )

    async def _pypi_releases(self, options: PypiReleasesOptions) -> AdapterResult:
        project = re.sub(r"[-_.]+", "-", options.project).lower()
        url = f"https://pypi.org/rss/project/{project}/releases.xml"
        result = await self._http.get(url, allowed_hosts=("pypi.org",))
        ensure_success(result, provider=self.provider_id)
        try:
            root = SafeElementTree.fromstring(result.content)
        except (ParseError, ValueError, DefusedXmlException) as exc:
            raise UpstreamError(f"PyPI release feed returned invalid XML: {project}") from exc
        channel = root.find("channel") if root.tag == "rss" else None
        if channel is None:
            raise UpstreamError(f"PyPI release feed is not an RSS channel: {project}")
        releases: list[tuple[dict[str, JsonValue], datetime]] = []
        for item in channel.findall("item"):
            version = self._child_text(item, "title")
            link = self._child_text(item, "link")
            published = feed_timestamp(self._child_text(item, "pubDate") or "")
            if (
                not version
                or published is None
                or link != f"https://pypi.org/project/{project}/{version}/"
            ):
                raise UpstreamError(f"PyPI release feed has a malformed release item: {project}")
            releases.append(
                (
                    {
                        "project": project,
                        "version": version,
                        "url": link,
                        "published_at": published.isoformat(),
                    },
                    published,
                )
            )
        limited = releases[: options.limit]
        return AdapterResult(
            data={
                "project": project,
                "releases": [release for release, _ in limited],
                "count": len(limited),
                "scope": (
                    "PyPI lists recent uploads in feed order, including possible prereleases. "
                    "Check each version for withdrawal and compatibility before use."
                ),
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            license="PyPI terms; package licenses vary",
            page=Page(next_cursor=None, total=len(releases)),
            primitives=[
                Document(
                    id=f"feeds:pypi.releases:{project}/{release['version']}",
                    provider="feeds",
                    title=f"{project} {release['version']}",
                    url=str(release["url"]),
                    document_type="package_release",
                    identifiers={
                        "project": project,
                        "version": str(release["version"]),
                        "release": f"{project}/{release['version']}",
                    },
                    published_at=published,
                    attributes=dict(release),
                )
                for release, published in limited
            ],
            attribution="PyPI release feed",
        )

    @staticmethod
    def _dataset(feed: dict[str, str]) -> Dataset:
        alias = feed["alias"]
        url = feed["url"]
        return Dataset(
            id=f"feeds:{alias}",
            provider="feeds",
            title=alias,
            name=alias,
            description="Configured RSS or Atom feed. Follow detail to read the latest entries.",
            url=url,
            distributions=[Distribution(url=url, title=alias)],
            identifiers={"alias": alias},
            attributes=dict(feed),
        )

    def _parse(self, content: bytes, feed: str, url: str) -> list[dict[str, JsonValue]]:
        try:
            root = SafeElementTree.fromstring(content)
        except (ParseError, ValueError, DefusedXmlException) as exc:
            raise UpstreamError(f"Feed returned invalid XML: {feed}") from exc
        kind = root.tag.rsplit("}", 1)[-1]
        channel = any(child.tag.rsplit("}", 1)[-1] == "channel" for child in root)
        if kind not in ("rss", "RDF", "feed") or (kind != "feed" and not channel):
            raise UpstreamError(f"The answer is not an RSS or Atom feed: {feed}")
        entries: list[dict[str, JsonValue]] = []
        rss_items = [element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "item"]
        if rss_items:
            for item in rss_items:
                entries.append(
                    {
                        "id": self._child_text(item, "guid") or self._child_text(item, "link"),
                        "title": self._child_text(item, "title") or "Untitled",
                        "url": _full_link(self._child_text(item, "link"), url),
                        "summary": self._child_text(item, "description"),
                        "published_at": self._child_text(item, "pubDate")
                        or self._child_text(item, "date"),
                        "author": self._child_text(item, "author"),
                    }
                )
            return entries
        atom_ns = "{http://www.w3.org/2005/Atom}"
        for entry in root.findall(f"{atom_ns}entry"):
            links = [one for one in entry.findall(f"{atom_ns}link") if one.attrib.get("href")]
            # alternate is the page itself, and the meaning of a link without rel.
            link = next(
                (one for one in links if one.attrib.get("rel", "alternate") == "alternate"),
                links[0] if links else None,
            )
            xml_base = "{http://www.w3.org/XML/1998/namespace}base"
            base = url
            for element in (root, entry, *([] if link is None else [link])):
                # A base that cannot be read is left out. The entry still counts.
                base = _joined(base, element.attrib.get(xml_base, "")) or base
            entries.append(
                {
                    "id": self._text(entry, f"{atom_ns}id")
                    or (link.attrib.get("href") if link is not None else None),
                    "title": self._text(entry, f"{atom_ns}title") or "Untitled",
                    "url": _full_link(link.attrib["href"], base) if link is not None else None,
                    "summary": self._text(entry, f"{atom_ns}summary")
                    or self._text(entry, f"{atom_ns}content"),
                    "published_at": self._text(entry, f"{atom_ns}published")
                    or self._text(entry, f"{atom_ns}updated"),
                    "author": self._text(entry, f"{atom_ns}author/{atom_ns}name"),
                }
            )
        if not entries and any(child.tag.rsplit("}", 1)[-1] == "entry" for child in root):
            raise UpstreamError(f"Feed entries could not be read: {feed}")
        return entries

    @staticmethod
    def _child_text(element: Element, local_name: str) -> str | None:
        for child in element:
            # An atom:link without text can stand before the link of an RSS item.
            if child.tag.rsplit("}", 1)[-1] == local_name and (value := (child.text or "").strip()):
                return value
        return None

    @staticmethod
    def _text(element: Element, path: str) -> str | None:
        value = element.findtext(path)
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _document(entry: dict[str, JsonValue], feed: str) -> Document:
        title = str(entry.get("title") or "Untitled")
        return Document(
            id=f"feeds:{feed}:{entry.get('id') or title}",
            provider="feeds",
            title=title,
            summary=str(entry.get("summary")) if entry.get("summary") else None,
            url=str(entry.get("url")) if entry.get("url") else None,
            document_type="feed_entry",
            authors=[str(entry["author"])] if entry.get("author") else [],
            published_at=feed_timestamp(str(entry.get("published_at") or "")),
            attributes=entry,
        )


class OAIAdapter(SourceAdapter):
    provider_id = "oai"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"repository.identify", "records.list", "records.get"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"site": sorted(self._settings.oai_sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OAI-PMH repositories",
            description="Harvest configured OAI-PMH repositories as normalized documents.",
            homepage="https://www.openarchives.org/pmh/",
            license="Repository and record-level licenses vary",
            attribution="OAI-PMH repository publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="repository.identify",
                    summary="Identify a configured OAI-PMH repository.",
                    input_model=OAISiteOptions,
                ),
                CapabilityDescriptor(
                    id="records.list",
                    summary="List records from a configured OAI-PMH repository.",
                    input_model=OAIRecordsOptions,
                ),
                CapabilityDescriptor(
                    id="records.get",
                    summary="Get one OAI-PMH record by identifier.",
                    input_model=OAIRecordOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "repository.identify":
            site = cast(OAISiteOptions, options)
            return await self._identify(site)
        if capability_id == "records.list":
            return await self._list(cast(OAIRecordsOptions, options))
        if capability_id == "records.get":
            return await self._get(cast(OAIRecordOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _site(self, site: str) -> tuple[str, tuple[str, ...]]:
        base = self._settings.oai_sites.get(site)
        if not base:
            raise InvalidOptions(f"Unknown configured OAI-PMH site: {site}")
        host = urlsplit(base).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured OAI-PMH URL: {site}")
        return base, (host,)

    async def _request(self, site: str, params: dict[str, str]) -> tuple[Element, str]:
        base, hosts = self._site(site)
        result = await self._http.get(base, allowed_hosts=hosts, params=params)
        ensure_success(result, provider=self.provider_id)
        try:
            root = SafeElementTree.fromstring(result.content)
        except (ParseError, ValueError, DefusedXmlException) as exc:
            raise UpstreamError("OAI-PMH returned invalid XML") from exc
        error = root.find("{http://www.openarchives.org/OAI/2.0/}error")
        code = error.attrib.get("code") if error is not None else None
        if code == "idDoesNotExist":
            raise ResourceNotFound(f"OAI-PMH record not found: {params.get('identifier')}")
        # noRecordsMatch is how a repository says that a list is empty.
        if error is not None and code != "noRecordsMatch":
            raise UpstreamError(f"OAI-PMH error: {code}")
        return root, result.url

    async def _identify(self, options: OAISiteOptions) -> AdapterResult:
        root, url = await self._request(options.site, {"verb": "Identify"})
        identify = root.find("{http://www.openarchives.org/OAI/2.0/}Identify")
        data: dict[str, JsonValue] = {}
        if identify is not None:
            for child in identify:
                tag = child.tag.rsplit("}", 1)[-1]
                data[tag] = child.text
        return AdapterResult(
            data={"repository": data},
            source_urls=[url],
            primitives=[self._repository(options.site, data, url)],
            attribution=f"OAI-PMH site: {options.site}",
        )

    @staticmethod
    def _repository(site: str, data: dict[str, JsonValue], request_url: str) -> Dataset:
        name_value = data.get("repositoryName")
        if not isinstance(name_value, str) or not name_value.strip():
            raise UpstreamError("OAI Identify returned no repository name")
        name = name_value.strip()
        base_value = data.get("baseURL")
        base_url = base_value if isinstance(base_value, str) and base_value.strip() else request_url
        description_value = data.get("description")
        description = description_value if isinstance(description_value, str) else None
        return Dataset(
            id=f"oai:{site}",
            provider="oai",
            title=name,
            name=name,
            description=description,
            url=base_url,
            identifiers={"site": site},
            attributes=dict(data),
        )

    async def _list(self, options: OAIRecordsOptions) -> AdapterResult:
        params = {
            "verb": "ListRecords",
            "metadataPrefix": options.metadata_prefix,
        }
        if options.set_spec:
            params["set"] = options.set_spec
        if options.from_date:
            params["from"] = options.from_date
        if options.until_date:
            params["until"] = options.until_date
        if options.resumption_token:
            params["resumptionToken"] = options.resumption_token
        root, url = await self._request(options.site, params)
        listed = root.find("{http://www.openarchives.org/OAI/2.0/}ListRecords")
        if listed is None and root.find("{http://www.openarchives.org/OAI/2.0/}error") is None:
            raise UpstreamError("OAI-PMH sent no record list")
        rows = [
            child
            for child in (listed if listed is not None else ())
            if child.tag != "{http://www.openarchives.org/OAI/2.0/}resumptionToken"
        ]
        records, note = named_rows(
            [
                self._record_to_dict(row)
                for row in rows
                if row.tag == "{http://www.openarchives.org/OAI/2.0/}record"
            ],
            len(rows),
            "identifier",
            "title",
            context="the OAI-PMH list",
        )
        token = root.findtext(".//{http://www.openarchives.org/OAI/2.0/}resumptionToken")
        limited = records[: options.limit]
        return AdapterResult(
            data={
                "site": options.site,
                "records": limited,
                "count": len(limited),
                "total": len(records),
                **note,
            },
            source_urls=[url],
            page=Page(next_cursor=token or None, total=len(records)),
            primitives=[self._document(record, options.site) for record in limited],
            attribution=f"OAI-PMH site: {options.site}",
        )

    async def _get(self, options: OAIRecordOptions) -> AdapterResult:
        root, url = await self._request(
            options.site,
            {
                "verb": "GetRecord",
                "identifier": options.identifier,
                "metadataPrefix": options.metadata_prefix,
            },
        )
        record = root.find(
            ".//{http://www.openarchives.org/OAI/2.0/}GetRecord/"
            "{http://www.openarchives.org/OAI/2.0/}record"
        )
        if record is None:
            raise UpstreamError(f"OAI-PMH sent no answer for {options.identifier}")
        data = self._record_to_dict(record)
        return AdapterResult(
            data={"record": data},
            source_urls=[url],
            primitives=[self._document(data, options.site)],
            attribution=f"OAI-PMH site: {options.site}",
        )

    @staticmethod
    def _record_to_dict(record: Element) -> dict[str, JsonValue]:
        ns = {
            "oai": "http://www.openarchives.org/OAI/2.0/",
            "dc": "http://purl.org/dc/elements/1.1/",
        }
        header = record.find("oai:header", ns)
        metadata = record.find("oai:metadata", ns)
        identifier = (
            header.findtext("oai:identifier", default="", namespaces=ns)
            if header is not None
            else ""
        )
        datestamp = (
            header.findtext("oai:datestamp", default="", namespaces=ns)
            if header is not None
            else ""
        )
        dc = None
        if metadata is not None:
            dc = metadata.find("{http://www.openarchives.org/OAI/2.0/oai_dc/}dc")
            if dc is None:
                dc = next(iter(metadata), None)
        values: dict[str, JsonValue] = {
            "identifier": identifier,
            "datestamp": datestamp,
        }
        if dc is not None:
            for child in dc:
                tag = child.tag.rsplit("}", 1)[-1]
                text = child.text.strip() if child.text and child.text.strip() else None
                if not text:
                    continue
                existing = values.get(tag)
                if existing is None:
                    values[tag] = text
                elif isinstance(existing, list):
                    existing.append(text)
                else:
                    values[tag] = [existing, text]
        return values

    @staticmethod
    def _document(record: dict[str, JsonValue], site: str) -> Document:
        title = record.get("title")
        title_text = (
            title if isinstance(title, str) else str(record.get("identifier") or "OAI record")
        )
        creators = record.get("creator")
        authors = (
            [creators]
            if isinstance(creators, str)
            else creators
            if isinstance(creators, list)
            else []
        )
        identifiers: dict[str, str] = {}
        identifier = record.get("identifier")
        if isinstance(identifier, str):
            identifiers["oai"] = identifier
        dc_identifier = record.get("identifier")
        url = None
        if isinstance(dc_identifier, str) and dc_identifier.startswith("http"):
            url = dc_identifier
        return Document(
            id=f"oai:{site}:{identifier or title_text}",
            provider="oai",
            title=title_text,
            summary=str(record.get("description")) if record.get("description") else None,
            url=url,
            identifiers=identifiers,
            document_type="oai_record",
            authors=[str(author) for author in authors],
            attributes=record,
        )
