"""General-purpose zero-key vertical sizing providers for B2B account intelligence.

Handles vertical-specific sizing metrics (hotel rooms, restaurant seats, hospital beds,
managed units/doors, fleet trucks, service bays, locations, facility square footage, etc.)
through two reusable primitives:

- ``osm-overpass`` (``places.sizing``): Bounded OpenStreetMap Overpass queries exposing
  structured physical-asset and capacity tags (``rooms``, ``beds``, ``stars``, ``capacity``,
  ``seats``, ``building:levels``, ``brand``, ``operator``) globally with zero API keys.
- ``page-extract`` (``metrics.extract``): First-party public webpage parser extracting
  ``schema.org`` JSON-LD properties (e.g. ``Hotel.numberOfRooms``) and cited vertical
  sizing claims with verbatim excerpts.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Observation, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, ensure_readable_html

_OVERPASS_ENDPOINTS = (
    ("overpass.openstreetmap.fr", "https://overpass.openstreetmap.fr/api/interpreter"),
    ("overpass-api.de", "https://overpass-api.de/api/interpreter"),
)
_MAX_OSM_BBOX_SPAN = 1.0
_OSM_TAG_PATTERN = r"^[a-zA-Z0-9:_-]{1,64}$"

_CAPACITY_TAGS = (
    "rooms",
    "beds",
    "stars",
    "capacity",
    "seats",
    "building:levels",
    "capacity:disabled",
    "capacity:charging",
    "berths",
    "pitches",
)

# (metric_type, unit, compiled_regex)
_VERTICAL_METRIC_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "rooms",
        "rooms",
        re.compile(
            r"\b(\d{1,5}(?:,\d{3})*)\+?\s+(?:guest\s+|hotel\s+|luxury\s+|spacious\s+)?"
            r"(?:rooms?|guestrooms?|suites?\s+and\s+rooms?)\b",
            re.I,
        ),
    ),
    (
        "units",
        "units",
        re.compile(
            r"\b(\d{1,6}(?:,\d{3})*)\+?\s+(?:residential\s+|rental\s+|apartment\s+|managed\s+)?"
            r"(?:units?|doors?)(?:\s+under\s+management|\s+managed)?\b",
            re.I,
        ),
    ),
    (
        "beds",
        "beds",
        re.compile(
            r"\b(\d{1,5}(?:,\d{3})*)\+?\s+(?:licensed\s+|hospital\s+|patient\s+|inpatient\s+)?"
            r"beds?\b",
            re.I,
        ),
    ),
    (
        "fleet_vehicles",
        "vehicles",
        re.compile(
            r"\b(\d{1,5}(?:,\d{3})*)\+?\s+(?:service\s+|delivery\s+|commercial\s+|fleet\s+|shuttle\s+)?"
            r"(?:trucks?|tractors?|trailers?|vehicles?|vans?)\b",
            re.I,
        ),
    ),
    (
        "bays",
        "bays",
        re.compile(
            r"\b(\d{1,4})\+?\s+(?:service\s+|repair\s+|maintenance\s+|truck\s+|shop\s+)?bays?\b",
            re.I,
        ),
    ),
    (
        "seats",
        "seats",
        re.compile(
            r"\b(\d{1,5}(?:,\d{3})*)\+?\s+(?:dining\s+|indoor\s+|outdoor\s+|patio\s+)?"
            r"(?:seats?|seat\s+capacity)\b",
            re.I,
        ),
    ),
    (
        "locations",
        "locations",
        re.compile(
            r"\b(\d{1,5}(?:,\d{3})*)\+?\s+(?:retail\s+|branch\s+|clinic\s+|store\s+|warehouse\s+)?"
            r"(?:locations?|branches|stores|clinics|warehouses|facilities|properties)\b",
            re.I,
        ),
    ),
    (
        "square_feet",
        "sq_ft",
        re.compile(
            r"\b(\d{1,3}(?:,\d{3})+|\d{4,7})\+?\s+(?:square\s+feet|sq\.?\s*ft\.?|sqft)\b",
            re.I,
        ),
    ),
    (
        "employees",
        "employees",
        re.compile(
            r"\b(\d{1,6}(?:,\d{3})*)\+?\s+(?:full-time\s+|dedicated\s+)?(?:employees|team\s+members|staff)\b",
            re.I,
        ),
    ),
)

_SCHEMA_NUMERIC_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("numberOfRooms", "rooms", "rooms"),
    ("numberOfEmployees", "employees", "employees"),
    ("maximumAttendeeCapacity", "capacity", "people"),
    ("floorSize", "square_feet", "sq_ft"),
)


class OsmSizingInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    min_lon: float = Field(ge=-180.0, le=180.0, description="Western bounding-box longitude.")
    max_lon: float = Field(ge=-180.0, le=180.0, description="Eastern bounding-box longitude.")
    min_lat: float = Field(ge=-90.0, le=90.0, description="Southern bounding-box latitude.")
    max_lat: float = Field(ge=-90.0, le=90.0, description="Northern bounding-box latitude.")
    tag_key: str = Field(
        default="tourism",
        pattern=_OSM_TAG_PATTERN,
        description="Primary OSM tag key (for example, tourism, amenity, building, shop).",
    )
    tag_value: str = Field(
        default="hotel",
        pattern=_OSM_TAG_PATTERN,
        description="Primary OSM tag value (for example, hotel, restaurant, hospital, parking).",
    )
    require_tag: str | None = Field(
        default=None,
        pattern=_OSM_TAG_PATTERN,
        description="Optional required sizing/capacity tag (for example, rooms, beds, capacity).",
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Optional case-insensitive name filter.",
    )
    limit: int = Field(default=25, ge=1, le=100, description="Maximum matching OSM places.")

    @model_validator(mode="after")
    def _validate_bbox(self) -> OsmSizingInput:
        if self.min_lon >= self.max_lon:
            raise ValueError("min_lon must be less than max_lon.")
        if self.min_lat >= self.max_lat:
            raise ValueError("min_lat must be less than max_lat.")
        if (self.max_lon - self.min_lon) > _MAX_OSM_BBOX_SPAN:
            raise ValueError(f"Longitude span must be <= {_MAX_OSM_BBOX_SPAN} degrees.")
        if (self.max_lat - self.min_lat) > _MAX_OSM_BBOX_SPAN:
            raise ValueError(f"Latitude span must be <= {_MAX_OSM_BBOX_SPAN} degrees.")
        return self


class PageExtractInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    url: str = Field(
        min_length=12,
        max_length=512,
        description="Public HTTPS company or property webpage URL to extract sizing metrics from.",
    )
    metrics: list[str] | None = Field(
        default=None,
        description=(
            "Optional subset of metric types to extract (rooms, units, beds, fleet_vehicles, "
            "bays, seats, locations, square_feet, employees). Omit to extract all."
        ),
    )

    @model_validator(mode="after")
    def _validate_url(self) -> PageExtractInput:
        parsed = urlsplit(self.url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("url must be a valid public HTTPS URL.")
        return self


def _parse_int_or_float(raw: Any) -> int | float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return raw
    if isinstance(raw, dict):
        return _parse_int_or_float(raw.get("value"))
    if isinstance(raw, str):
        cleaned = raw.replace(",", "").strip()
        if re.fullmatch(r"\d+", cleaned):
            return int(cleaned)
        if re.fullmatch(r"\d+\.\d+", cleaned):
            return float(cleaned)
    return None


def _build_overpass_query(options: OsmSizingInput) -> str:
    bbox = f"{options.min_lat},{options.min_lon},{options.max_lat},{options.max_lon}"
    tag_filter = f'["{options.tag_key}"="{options.tag_value}"]'
    if options.require_tag:
        tag_filter += f'["{options.require_tag}"]'
    # Request slightly more than limit if client-side name filtering is active.
    fetch_limit = min(options.limit * 4 if options.query else options.limit, 200)
    return (
        f"[out:json][timeout:20];("
        f"node{tag_filter}({bbox});"
        f"way{tag_filter}({bbox});"
        f"relation{tag_filter}({bbox});"
        f");out center tags {fetch_limit};"
    )


def _format_osm_address(tags: dict[str, str]) -> str | None:
    street = " ".join(
        p for p in (tags.get("addr:housenumber"), tags.get("addr:street")) if p
    ).strip()
    parts = [
        p
        for p in (
            street or None,
            tags.get("addr:city"),
            tags.get("addr:state"),
            tags.get("addr:postcode"),
            tags.get("addr:country"),
        )
        if p
    ]
    return ", ".join(parts) if parts else None


class OsmOverpassAdapter(SourceAdapter):
    """Query OpenStreetMap Overpass API for physical-asset and capacity tags globally."""

    provider_id = "osm-overpass"
    discovery_hosts = ("overpass.openstreetmap.fr", "overpass-api.de")

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenStreetMap Asset & Capacity Sizing (Overpass)",
            description=(
                "Query bounded OpenStreetMap areas for structured physical-asset sizing tags "
                "such as hotel rooms, restaurant seats, hospital beds, parking capacity, and "
                "building levels."
            ),
            homepage="https://wiki.openstreetmap.org/wiki/Overpass_API",
            license="Open Database License (ODbL) 1.0.",
            attribution="OpenStreetMap contributors via Overpass API",
            capabilities=(
                CapabilityDescriptor(
                    id="places.sizing",
                    input_model=OsmSizingInput,
                    summary="Find physical assets and capacity/sizing tags in a bounding box.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"places.sizing"}

    async def _fetch_overpass(self, query: str) -> HttpResult:
        encoded = quote(query)
        last_error: Exception | None = None
        for host, base_url in _OVERPASS_ENDPOINTS:
            url = f"{base_url}?data={encoded}"
            try:
                res = await self.http.get(
                    url,
                    headers={"Accept": "application/json"},
                    allowed_hosts=(host,),
                )
                if 200 <= res.status_code < 300:
                    # Ensure valid JSON before accepting mirror response.
                    as_object(res.json())
                    return res
                last_error = UpstreamError(
                    f"Overpass host {host} returned HTTP {res.status_code}",
                    upstream_status=res.status_code,
                )
            except Exception as exc:
                last_error = exc
        raise UpstreamError(f"Overpass query failed across mirrors: {last_error}")

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "places.sizing" or not isinstance(options, OsmSizingInput):
            raise UpstreamError("Expected places.sizing with OsmSizingInput")
        query = _build_overpass_query(options)
        result = await self._fetch_overpass(query)
        payload = as_object(result.json())
        elements = as_list(payload.get("elements"))

        primitives: list[Primitive] = []
        rows_out: list[dict[str, JsonValue]] = []
        needle = options.query.lower() if options.query else None

        for raw in elements:
            el = as_object(raw)
            raw_tags = as_object(el.get("tags"))
            tags = {k: str(v) for k, v in raw_tags.items() if v is not None}
            name = tags.get("name") or tags.get("brand") or f"{options.tag_value} #{el.get('id')}"
            if needle and needle not in name.lower():
                continue

            el_type = str(el.get("type") or "node")
            el_id = str(el.get("id") or "")
            center = as_object(el.get("center")) if isinstance(el.get("center"), dict) else el
            lat_raw = center.get("lat")
            lon_raw = center.get("lon")
            lat = float(lat_raw) if isinstance(lat_raw, (int, float)) else None
            lon = float(lon_raw) if isinstance(lon_raw, (int, float)) else None

            sizing: dict[str, JsonValue] = {}
            for cap_key in _CAPACITY_TAGS:
                if cap_key in tags:
                    parsed = _parse_int_or_float(tags[cap_key])
                    sizing[cap_key] = parsed if parsed is not None else tags[cap_key]

            address = _format_osm_address(tags)
            website = tags.get("website") or tags.get("contact:website")
            phone = tags.get("phone") or tags.get("contact:phone")
            osm_url = f"https://www.openstreetmap.org/{el_type}/{el_id}"

            sizing_summary = ", ".join(f"{k}={v}" for k, v in sizing.items()) or None

            primitives.append(
                Place(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{el_type}:{el_id}",
                    title=name,
                    summary=sizing_summary,
                    name=name,
                    latitude=lat,
                    longitude=lon,
                    address=address,
                    place_type=f"{options.tag_key}:{options.tag_value}",
                    url=website or osm_url,
                    identifiers={
                        "osm_id": f"{el_type}/{el_id}",
                        **({"wikidata": tags["wikidata"]} if "wikidata" in tags else {}),
                    },
                    labels=[
                        "published_exact",
                        "osm",
                        options.tag_value,
                        *(list(sizing.keys())),
                    ],
                    attributes={
                        "osm_url": osm_url,
                        "website": website,
                        "phone": phone,
                        "brand": tags.get("brand"),
                        "operator": tags.get("operator"),
                        "sizing": sizing,
                        "verification_tier": "published_exact",
                    },
                )
            )
            rows_out.append(
                {
                    "osm_id": f"{el_type}/{el_id}",
                    "name": name,
                    "address": address,
                    "latitude": lat,
                    "longitude": lon,
                    "website": website,
                    "phone": phone,
                    "brand": tags.get("brand"),
                    "operator": tags.get("operator"),
                    "sizing": sizing,
                    "osm_url": osm_url,
                }
            )
            if len(rows_out) >= options.limit:
                break

        return AdapterResult(
            primitives=primitives,
            data={
                "tag_key": options.tag_key,
                "tag_value": options.tag_value,
                "require_tag": options.require_tag,
                "count": len(rows_out),
                "verification_tier": "published_exact",
                "places": rows_out,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def _iter_jsonld_objects(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        graph = node.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                found.extend(_iter_jsonld_objects(item))
    elif isinstance(node, list):
        for item in node:
            found.extend(_iter_jsonld_objects(item))
    return found


def extract_page_metrics(
    html: str,
    *,
    allowed_metrics: set[str] | None = None,
) -> tuple[list[dict[str, JsonValue]], list[dict[str, JsonValue]]]:
    soup = BeautifulSoup(html, "html.parser")
    schema_entities: list[dict[str, JsonValue]] = []
    extracted: list[dict[str, JsonValue]] = []
    seen: set[tuple[str, str, str]] = set()

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw_text = script.string or script.get_text()
        if not raw_text or not raw_text.strip():
            continue
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            continue
        for obj in _iter_jsonld_objects(parsed):
            schema_type = obj.get("@type")
            name = obj.get("name")
            summary: dict[str, JsonValue] = {}
            if isinstance(schema_type, (str, list)):
                summary["@type"] = (
                    schema_type if isinstance(schema_type, str) else [str(x) for x in schema_type]
                )
            if isinstance(name, str) and name.strip():
                summary["name"] = name.strip()
            for field_name in ("telephone", "priceRange", "url"):
                val = obj.get(field_name)
                if isinstance(val, str) and val.strip():
                    summary[field_name] = val.strip()
            star = obj.get("starRating")
            if isinstance(star, dict) and star.get("ratingValue") is not None:
                summary["starRating"] = str(star["ratingValue"])

            for field_name, metric_type, unit in _SCHEMA_NUMERIC_FIELDS:
                if field_name not in obj:
                    continue
                if allowed_metrics and metric_type not in allowed_metrics:
                    continue
                val = _parse_int_or_float(obj[field_name])
                if val is None:
                    continue
                summary[field_name] = val
                key = (metric_type, str(val), "schema_org")
                if key not in seen:
                    seen.add(key)
                    extracted.append(
                        {
                            "metric": metric_type,
                            "value": val,
                            "unit": unit,
                            "source": "schema_org",
                            "verification_tier": "published_exact",
                            "excerpt": f"schema.org {schema_type}.{field_name} = {val}",
                        }
                    )
            if summary:
                schema_entities.append(summary)

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    for metric_type, unit, pattern in _VERTICAL_METRIC_PATTERNS:
        if allowed_metrics and metric_type not in allowed_metrics:
            continue
        for match in pattern.finditer(text):
            val = _parse_int_or_float(match.group(1))
            if val is None or val <= 0:
                continue
            key = (metric_type, str(val), "page_text")
            if key in seen:
                continue
            seen.add(key)
            start = max(0, match.start() - 50)
            end = min(len(text), match.end() + 70)
            extracted.append(
                {
                    "metric": metric_type,
                    "value": val,
                    "unit": unit,
                    "source": "page_text",
                    "verification_tier": "published_exact",
                    "excerpt": text[start:end].strip(),
                }
            )
            if sum(1 for m in extracted if m["metric"] == metric_type) >= 3:
                break

    return extracted, schema_entities


class PageExtractAdapter(SourceAdapter):
    """Extract schema.org properties and vertical sizing claims from a public company webpage."""

    provider_id = "page-extract"

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="First-Party Webpage Sizing & Schema.org Extractor",
            description=(
                "Read a public HTTPS company or property webpage to extract schema.org JSON-LD "
                "attributes (such as Hotel.numberOfRooms) and cited vertical sizing metrics "
                "(rooms, units/doors, beds, trucks, bays, seats, locations, square feet)."
            ),
            homepage="https://schema.org/",
            license="Publicly published webpage metadata and text.",
            attribution="Target public webpage",
            capabilities=(
                CapabilityDescriptor(
                    id="metrics.extract",
                    input_model=PageExtractInput,
                    summary="Extract schema.org specs and cited sizing metrics from a public URL.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"metrics.extract"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "metrics.extract" or not isinstance(options, PageExtractInput):
            raise UpstreamError("Expected metrics.extract with PageExtractInput")
        host = urlsplit(options.url).hostname
        if not host:
            raise UpstreamError("URL has no hostname")
        bare = host.removeprefix("www.")
        result = await self.http.get(options.url, allowed_hosts=(bare, f"*.{bare}"))
        ensure_success(result, provider=self.provider_id)
        html = ensure_readable_html(result, context=f"{self.provider_id} ({options.url})")

        allowed = set(options.metrics) if options.metrics else None
        metrics, schema_entities = extract_page_metrics(html, allowed_metrics=allowed)
        now = datetime.now(UTC)

        primitives: list[Primitive] = []
        for idx, item in enumerate(metrics):
            metric_name = str(item["metric"])
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{host}:{metric_name}:{idx}",
                    title=f"{host} reports {item['value']} {item['unit']} ({item['source']})",
                    metric=f"vertical_{metric_name}",
                    value=item["value"],
                    unit=str(item["unit"]),
                    observed_at=now,
                    url=result.url,
                    identifiers={"host": host},
                    labels=["published_exact", metric_name, str(item["source"])],
                    dimensions={
                        "source": item["source"],
                        "verification_tier": "published_exact",
                        "excerpt": item["excerpt"],
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "url": result.url,
                "metric_count": len(metrics),
                "verification_tier": "published_exact",
                "metrics": metrics,
                "schema_org_entities": schema_entities[:10],
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        OsmOverpassAdapter(http),
        PageExtractAdapter(http),
    ]
