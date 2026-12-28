"""Independent AllBiz public directory adapter.

Reads AllBiz's public search and business profile pages with a browser TLS stack
(``curl_cffi``) because the site rejects plain HTTP clients at Cloudflare. The
parser extracts the server-rendered structured business payload and its contacts,
phones, emails, address, website, hours and firmographics with source URLs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Organization, Person, Primitive
from pergamon.prospect_identity import host
from pergamon.providers.base import SourceAdapter
from pergamon.providers.directories import (
    joined_note,
    more_pages,
    skipped_note,
    states_no_results,
    unread_search,
    website_note,
    website_texts_note,
)
from pergamon.providers.utils import site_fields

ALLBIZ_HOSTS = ("www.allbiz.com",)
ALLBIZ_SEARCH_URL = "https://www.allbiz.com/search"
ALLBIZ_BUSINESS_PREFIX = "https://www.allbiz.com/business/"
_BUSINESS_PATH = re.compile(r"^/business/[A-Za-z0-9][A-Za-z0-9._~%-]*/?$")
_FLIGHT_PUSH = re.compile(r"self\.__next_f\.push\(\[1,(\"(?:\\.|[^\"\\])*\")\]\)")


class AllBizSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="Business name or search terms, e.g. 'Magnetic Ticket & Label'.",
    )
    location: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City, state or postal code to narrow a common name, e.g. 'Dallas, TX'.",
    )
    limit: int = Field(default=10, ge=1, le=25, description="Maximum business cards to return.")
    page: int = Field(default=1, ge=1, le=50, description="1-indexed search result page.")


class AllBizProfileOptions(BaseModel, extra="forbid"):
    url: str = Field(
        min_length=1,
        max_length=500,
        description="Exact AllBiz business URL returned by businesses.search.",
    )

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "www.allbiz.com"
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or not _BUSINESS_PATH.fullmatch(parsed.path)
        ):
            raise ValueError("Use an exact https://www.allbiz.com/business/... URL from search")
        return value.rstrip("/")


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned or None


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _site(printed: object, name: str) -> dict[str, JsonValue]:
    """The company's own site, or the page on another site that stands in its place."""
    fields = site_fields(printed, name, add_scheme=False)
    if host(str(fields["web_page"] or "")) == "allbiz.com":
        fields["web_page"] = None  # The address of the AllBiz profile itself is in url already.
    return fields


def _strings(value: object) -> list[str]:
    return [item for item in (_text(item) for item in _as_list(value)) if item is not None]


def _has_class_suffix(element: Tag, suffix: str) -> bool:
    classes = element.get("class")
    if isinstance(classes, str):
        values = classes.split()
    elif isinstance(classes, list):
        values = [item for item in classes if isinstance(item, str)]
    else:
        values = []
    return any(item.endswith("__" + suffix) for item in values)


def _class_element(root: Tag, suffix: str) -> Tag | None:
    for element in root.find_all(True):
        if _has_class_suffix(element, suffix):
            return element
    return None


def _class_elements(root: Tag, suffix: str) -> list[Tag]:
    return [element for element in root.find_all(True) if _has_class_suffix(element, suffix)]


def _hydrate_templates(soup: BeautifulSoup) -> None:
    """React streams late result fields into hidden S:n nodes for P:n templates."""
    for template in list(soup.find_all("template")):
        template_id = template.get("id")
        if not isinstance(template_id, str) or not template_id.startswith("P:"):
            continue
        segment = soup.find("div", id="S:" + template_id[2:])
        if not isinstance(segment, Tag):
            continue
        for child in list(segment.contents):
            template.insert_before(child)
        template.decompose()


def _profile_url_from_href(href: str | None) -> str | None:
    if not href:
        return None
    parsed = urlsplit(href)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "www.allbiz.com"
        or parsed.query
        or parsed.fragment
        or not _BUSINESS_PATH.fullmatch(parsed.path)
    ):
        return None
    return ALLBIZ_BUSINESS_PREFIX + parsed.path.removeprefix("/business/").rstrip("/")


def _slug_from_url(url: str) -> str:
    return urlsplit(url).path.removeprefix("/business/").strip("/")


def _search_records(html: str, page: int = 1) -> tuple[list[dict[str, Any]], int | None, int]:
    """Return the readable listings, the stated total and how many listings could not be read."""
    soup = BeautifulSoup(html, "html.parser")
    _hydrate_templates(soup)
    total: int | None = None
    for band in _class_elements(soup, "countBand"):
        value = _text(band.get_text(" ", strip=True))
        if value:
            match = re.search(r"([\d,]+)\s+Results?", value, re.IGNORECASE)
            if match:
                total = int(match.group(1).replace(",", ""))
                break
            if value.casefold().startswith("no result"):
                total = 0
                break
    records: list[dict[str, Any]] = []
    rows = [row for row in soup.find_all("li") if _has_class_suffix(row, "resultRow")]
    for row in rows:
        name_link = _class_element(row, "bizName")
        if name_link is None:
            continue
        name = _text(name_link.get_text(" ", strip=True))
        href = name_link.get("href")
        profile_url = _profile_url_from_href(href if isinstance(href, str) else None)
        if not name or not profile_url:
            continue
        addr_tag = _class_element(row, "addrRow")
        address = _text(addr_tag.get_text(" ", strip=True)) if addr_tag else None
        phone_link = _class_element(row, "actionBtn")
        phone = _text(phone_link.get_text(" ", strip=True)) if phone_link else None
        rating_tag = _class_element(row, "ratingNumber")
        rating: float | None = None
        if rating_tag:
            try:
                rating = float(rating_tag.get_text(strip=True))
            except ValueError:
                rating = None
        reviews_tag = _class_element(row, "reviewCount")
        reviews: int | None = None
        if reviews_tag:
            digits = re.sub(r"[^\d]", "", reviews_tag.get_text(" ", strip=True))
            if digits:
                reviews = int(digits)
        website_tag = _class_element(row, "webLink")
        printed = website_tag.get_text(" ", strip=True) if website_tag else None
        distance_tag = _class_element(row, "distance")
        distance = _text(distance_tag.get_text(" ", strip=True)) if distance_tag else None
        social_links: list[str] = []
        for social in _class_elements(row, "socialIcon"):
            title = social.get("title")
            if isinstance(title, str) and title and title not in social_links:
                social_links.append(title)
        slug = _slug_from_url(profile_url)
        records.append(
            {
                "slug": slug,
                "name": name,
                "address": address,
                "phone": phone,
                **_site(printed, name),
                "rating": rating,
                "reviews": reviews,
                "distance": distance,
                "social_links": social_links,
                "url": profile_url,
            }
        )
    if not records:
        links = "a[href*='/business/']"
        # A count without listings is a broken first page. After a later page it is the end.
        ended = page > 1 and bool(total) and soup.select_one(links) is None
        stated = total == 0 or ended or (total is None and states_no_results(soup, links))
        if rows or not stated:
            raise unread_search("AllBiz")
    return records, total, len(rows) - len(records)


def _flight_text(html: str) -> str:
    chunks: list[str] = []
    for match in _FLIGHT_PUSH.finditer(html):
        try:
            chunks.append(cast(str, json.loads(match.group(1))))
        except json.JSONDecodeError:
            continue
    return "".join(chunks)


def _business_payload(html: str, requested_slug: str) -> dict[str, Any]:
    """Find the main business object in Next.js RSC data, avoiding related cards."""
    text = _flight_text(html)
    decoder = json.JSONDecoder()
    fallback: dict[str, Any] | None = None
    for match in re.finditer(r'"business":\{', text):
        start = match.start() + len('"business":')
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        obj = _as_dict(value)
        if not _text(obj.get("name")):
            continue
        if _text(obj.get("urlAllBiz")) == requested_slug:
            return obj
        if fallback is None and isinstance(obj.get("contacts"), list):
            fallback = obj
    if fallback is not None:
        return fallback
    # Fall back to JSON-LD when RSC data is absent or changed.
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            payload = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        values = payload if isinstance(payload, list) else [payload]
        for value in values:
            obj = _as_dict(value)
            if obj.get("@type") == "LocalBusiness" and _text(obj.get("name")):
                people = obj.get("employees")
                return {
                    "name": obj.get("name"),
                    "fullAddress": obj.get("address"),
                    "website": obj.get("url"),
                    "description": obj.get("description"),
                    "phones": {"primary": obj.get("telephone")},
                    "emails": [obj.get("email")] if _text(obj.get("email")) else [],
                    **({} if people is None else {"contacts": people}),
                    "founded": obj.get("foundingDate"),
                    "numberOfEmployees": obj.get("numberOfEmployees"),
                    "faqs": [],
                }
    raise UpstreamError("AllBiz profile layout changed or the business record is missing")


def _normalize_categories(
    payload: dict[str, Any],
) -> tuple[list[str], list[dict[str, str]], str | None]:
    category_names: list[str] = []
    for item in _as_list(payload.get("categories")):
        category = _as_dict(item)
        name = _text(category.get("isicName"))
        if name and name not in category_names:
            category_names.append(name)
    for name in _strings(payload.get("isicNames")):
        if name not in category_names:
            category_names.append(name)
    naics: list[dict[str, str]] = []
    for item in _as_list(payload.get("naicsCodes")):
        row = _as_dict(item)
        code = _text(row.get("code"))
        title = _text(row.get("title"))
        if code or title:
            naics.append({"code": code or "", "title": title or ""})
    primary = payload.get("primaryCategory")
    primary_name = _text(_as_dict(primary).get("name")) if isinstance(primary, dict) else None
    if primary_name is None and isinstance(primary, str) and not primary.startswith("$"):
        primary_name = _text(primary)
    if primary_name is None and category_names:
        primary_name = category_names[0]
    if primary_name is None and naics:
        primary_name = naics[0]["title"] or None
    return category_names, naics, primary_name


def _normalize_contacts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    contacts: list[dict[str, Any]] = []
    for item in _as_list(payload.get("contacts")):
        row = _as_dict(item)
        name = _text(row.get("name"))
        if not name:
            continue
        contacts.append(
            {
                "id": _text(row.get("id")) or name,
                "name": name,
                "position": _text(row.get("position")),
                "phones": _strings(row.get("phones")),
                "fax": _text(row.get("fax")),
                "emails": _strings(row.get("emails")),
            }
        )
    return contacts


def _contacts_note(payload: dict[str, Any], contacts: list[dict[str, Any]]) -> dict[str, JsonValue]:
    """An empty or null contacts field means that nobody is listed."""
    listed = payload.get("contacts", "missing")
    if listed is None or isinstance(listed, list):
        return skipped_note(len(listed or []) - len(contacts), "listed contacts")
    return {
        "note": "The contact list could not be read. "
        "This is not evidence that AllBiz lists no contacts."
    }


def _normalize_profile(
    payload: dict[str, Any], requested_slug: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    name = _text(payload.get("name"))
    if not name:
        raise UpstreamError("AllBiz profile is missing a business name")
    slug = _text(payload.get("urlAllBiz")) or requested_slug
    address = _text(payload.get("fullAddress")) or _text(payload.get("address"))
    location_obj = _as_dict(payload.get("location"))
    city = _text(location_obj.get("cityName"))
    state = _text(location_obj.get("admin1"))
    country = _text(location_obj.get("countryName"))
    location_text = _text(payload.get("cityAdmin")) or " ".join(
        part for part in (city, state) if part
    ) or None
    phone_obj = _as_dict(payload.get("phones"))
    national_phones = _strings(phone_obj.get("national"))
    raw_phones = _strings(phone_obj.get("raw"))
    primary_phone = _text(phone_obj.get("primary")) or (
        national_phones[0] if national_phones else None
    )
    emails = _strings(payload.get("emails"))
    contacts = _normalize_contacts(payload)
    categories, naics, primary_category = _normalize_categories(payload)
    site = _site(payload.get("website"), name)
    description = _text(payload.get("description"))
    social_links: list[dict[str, str]] = []
    for item in _as_list(payload.get("socialLinks")):
        link = _as_dict(item)
        url = _text(link.get("original_wlink"))
        label = _text(link.get("label"))
        if url and url.startswith(("http://", "https://")):
            social_links.append({"label": label or "Link", "url": url})
    hours: list[dict[str, Any]] = []
    for item in _as_list(payload.get("groupedHours")):
        day = _as_dict(item)
        day_name = _text(day.get("day_string"))
        ranges: list[str] = []
        for range_item in _as_list(day.get("hour_ranges")):
            range_row = _as_dict(range_item)
            info = _as_dict(range_row.get("range_info"))
            formatted = _text(info.get("formatted_range_str"))
            if formatted is None:
                if range_row.get("kind") == "closed":
                    formatted = "Closed"
                elif range_row.get("opens") and range_row.get("closes"):
                    formatted = f"{range_row['opens']}-{range_row['closes']}"
            if formatted:
                ranges.append(formatted)
        if day_name:
            hours.append({"day": day_name, "hours": ranges})
    additional: list[dict[str, str]] = []
    for item in _as_list(payload.get("additionalInformation")):
        row = _as_dict(item)
        label = _text(row.get("label"))
        value = _text(row.get("value"))
        if label and value:
            additional.append({"label": label, "value": value})
    rank = _as_dict(payload.get("rankInfoExternals"))
    rating = payload.get("rating")
    reviews = rank.get("review_count")
    if not isinstance(rating, (int, float)):
        rating = None
    if not isinstance(reviews, int):
        reviews = None
    lat = payload.get("lat")
    lng = payload.get("lng")
    sales_raw = _text(payload.get("sales"))
    annual_sales = (
        "$" + sales_raw.lstrip("$") if sales_raw and sales_raw.startswith("$") else sales_raw
    )
    founded = payload.get("founded")
    business_age = payload.get("businessAge")
    recorded: dict[str, Any] = {
        "slug": slug,
        "name": name,
        "url": ALLBIZ_BUSINESS_PREFIX + slug,
        "address": address,
        "location": location_text,
        "city": city,
        "state": state,
        "country": country,
        "postal_code": _text(payload.get("postalCode")),
        "latitude": float(lat) if isinstance(lat, (int, float)) else None,
        "longitude": float(lng) if isinstance(lng, (int, float)) else None,
        **site,
        "website_note": website_note(site),
        "description": description,
        "primary_category": primary_category,
        "categories": categories,
        "naics_codes": naics,
        "phone": primary_phone,
        "phones": national_phones,
        "raw_phones": raw_phones,
        "fax": _text(payload.get("fax")),
        "toll_free": _text(payload.get("tollFree")),
        "emails": emails,
        "contacts": contacts,
        "social_links": social_links,
        "hours": hours,
        "founded": int(founded) if isinstance(founded, (int, float)) else None,
        "business_age": int(business_age) if isinstance(business_age, (int, float)) else None,
        "employee_range": _text(payload.get("numberOfEmployees")),
        "annual_sales_range": annual_sales,
        "rating": float(rating) if isinstance(rating, (int, float)) else None,
        "review_count": reviews,
        "is_verified": payload.get("isVerified")
        if isinstance(payload.get("isVerified"), bool)
        else None,
        "is_historical": payload.get("isHistorical")
        if isinstance(payload.get("isHistorical"), bool)
        else None,
        "active": payload.get("active") if isinstance(payload.get("active"), bool) else None,
        "additional_information": additional,
    }
    return recorded, contacts


def _is_challenge_response(result: HttpResult) -> bool:
    text = result.text.casefold()
    if result.header("cf-mitigated") is not None:
        return True
    if (
        "cf-chl" in text
        or "attention required! | cloudflare" in text
        or "verify you are human" in text
    ):
        return True
    if "<title>just a moment" in text or (
        "just a moment" in text and ("cloudflare" in text or "enable javascript" in text)
    ):
        return True
    return result.status_code == 403 and "just a moment" in text


class AllBizAdapter(SourceAdapter):
    provider_id = "allbiz"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search", "profiles.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="AllBiz Business Directory",
            description=(
                "Search AllBiz public business listings and read business profiles with "
                "listed contacts, emails, phones, address, website, hours and firmographics."
            ),
            homepage="https://www.allbiz.com",
            license=(
                "AllBiz public directory listings; verify current terms and treat listed "
                "contacts and firmographics as directory claims, not independently verified facts"
            ),
            attribution="AllBiz",
            capabilities=(
                CapabilityDescriptor(
                    id="businesses.search",
                    summary=(
                        "Search one page of public AllBiz business listings by name and location."
                    ),
                    input_model=AllBizSearchOptions,
                ),
                CapabilityDescriptor(
                    id="profiles.get",
                    summary="Read an AllBiz business profile and its listed contacts by exact URL.",
                    input_model=AllBizProfileOptions,
                ),
            ),
        )

    async def _fetch(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
    ) -> HttpResult:
        result = await self._http.get(
            url,
            allowed_hosts=ALLBIZ_HOSTS,
            params=params,
            browser=True,
        )
        if _is_challenge_response(result):
            raise UpstreamRejected(
                "AllBiz returned a Cloudflare challenge; the page could not be read",
                upstream_status=result.status_code or 403,
            )
        ensure_success(result, provider=self.provider_id)
        return result

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search":
            opts = cast(AllBizSearchOptions, options)
            params = {"ss": opts.query}
            if opts.location:
                params["searchcity"] = opts.location
            if opts.page > 1:
                params["p"] = str(opts.page)
            result = await self._fetch(ALLBIZ_SEARCH_URL, params=params)
            records, total, skipped = _search_records(result.text, opts.page)
            limited = records[: opts.limit]
            following, cut, told = more_pages(
                result.text, "AllBiz", opts, 25, len(records), total and max(0, total - skipped)
            )
            primitives: list[Primitive] = []
            for row in limited:
                slug = str(row.get("slug") or "")
                address = _text(row.get("address"))
                website = _text(row.get("website"))
                name = str(row.get("name") or slug)
                attributes: dict[str, JsonValue] = {
                    key: value
                    for key, value in row.items()
                    if key
                    in (
                        "slug",
                        "phone",
                        "rating",
                        "reviews",
                        "distance",
                        "social_links",
                        "address",
                        "website",
                        "website_text",
                        "web_page",
                    )
                    and value is not None
                }
                primitives.append(
                    Organization(
                        id=primitive_id(self.provider_id, slug or name),
                        provider=self.provider_id,
                        title=name,
                        name=name,
                        url=str(row.get("url") or ALLBIZ_BUSINESS_PREFIX + slug),
                        identifiers={"allbiz_slug": slug} if slug else {},
                        headquarters=address,
                        location=address,
                        website=website,
                        attributes=attributes,
                    )
                )
            return AdapterResult(
                data=cast(JsonValue, {
                    "query": opts.query,
                    "location": opts.location,
                    "page": opts.page,
                    "businesses": limited,
                    "count": len(limited),
                    "total": total,
                    **({"truncated": True, "on_this_page": len(records)} if cut else {}),
                    **joined_note([*told, *website_texts_note(limited)], skipped_note(skipped)),
                }),
                source_urls=[result.url],
                page=Page(next_cursor=following, total=total)
                if following or total is not None
                else None,
                primitives=primitives,
                cache_ttl_seconds=86400,
            )
        if capability_id == "profiles.get":
            profile = cast(AllBizProfileOptions, options)
            result = await self._fetch(profile.url)
            slug = _slug_from_url(profile.url)
            payload = _business_payload(result.text, slug)
            record, contacts = _normalize_profile(payload, slug)
            company_name = str(record["name"])
            profile_url = str(record["url"])
            record["source_url"] = result.url
            profile_primitives: list[Primitive] = [
                Organization(
                    id=primitive_id(self.provider_id, slug),
                    provider=self.provider_id,
                    title=company_name,
                    name=company_name,
                    url=profile_url,
                    identifiers={"allbiz_slug": slug},
                    headquarters=_text(record.get("address")),
                    location=_text(record.get("location")) or _text(record.get("address")),
                    website=_text(record.get("website")),
                    description=_text(record.get("description")),
                    industry=_text(record.get("primary_category")),
                    attributes=cast(dict[str, JsonValue], record),
                )
            ]
            for index, contact in enumerate(contacts):
                contact_name = str(contact.get("name") or "")
                if not contact_name:
                    continue
                role = _text(contact.get("position"))
                contact_id = _text(contact.get("id")) or f"{slug}:{index}"
                attributes = {
                    key: value
                    for key, value in contact.items()
                    if key in ("position", "phones", "fax", "emails")
                }
                profile_primitives.append(
                    Person(
                        id=primitive_id(self.provider_id, contact_id),
                        provider=self.provider_id,
                        title=contact_name,
                        name=contact_name,
                        url=profile_url,
                        identifiers={"allbiz_contact_id": contact_id},
                        roles=[role] if role else [],
                        affiliations=[company_name],
                        attributes=attributes,
                    )
                )
            return AdapterResult(
                data=cast(
                    JsonValue,
                    {"business": record, "contacts": contacts, **_contacts_note(payload, contacts)},
                ),
                source_urls=[result.url],
                primitives=profile_primitives,
                cache_ttl_seconds=86400,
            )
        raise UpstreamError(f"Unsupported capability: {capability_id}")
