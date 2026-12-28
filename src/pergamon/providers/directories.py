"""Yellow Pages and Better Business Bureau public directory adapters.

Both sites publish public HTML listings. Yellow Pages answers an ordinary request.
BBB rejects some plain httpx requests with a Cloudflare challenge and is read through the
browser TLS stack. The adapters keep fixed-host URLs, parse the server-published
structured records and fail honestly on a renewed challenge or changed layout.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Protocol, cast
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, HttpResult, ensure_success, replaceable
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Organization, Person, Primitive
from pergamon.prospect_identity import _is_platform_host, host
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import site_fields

_YELLOWPAGES_HOSTS = ("www.yellowpages.com", "yellowpages.com")
_LAST_PAGE = 50
_BBB_HOSTS = ("www.bbb.org", "bbb.org")
# Yellow Pages builds a page at these addresses for a business and links to it as the website.
_YP_OWN_PAGES = re.compile(r"(?:^|\.)(?:yellowpages|localsearch)\.com$")
_BBB_OWN_PAGES = re.compile(r"(?:^|\.)bbb\.org$")
# A link inside the directory itself, a mail link or a telephone link leads to no website.
_NO_SITE_LINK = re.compile(r"/(?!/)|[#?]|(?:javascript|mailto|tel):", re.IGNORECASE)
_YP_NO_WEBSITE = (
    "The website link of this listing leads to a page that Yellow Pages made itself, not to a "
    "site of the business, so website is empty. directory_page holds the link. Such a page can "
    "also be about another business."
)
_NO_ADDRESS = (
    "A website is printed, but its text is not one full web address, so website is empty. "
    "website_text holds the text."
)
_MORE_TEXT = (
    "More is printed than one web address. website is the first site in it, and website_text holds "
    "all of it."
)
_DIRECTORY_SITES = ("allbiz.com", "bbb.org", "localsearch.com", "yellowpages.com")
# A shop or a small firm often has its only site under its own name at one of these.
_SITE_BUILDERS = (
    "blogspot.com",
    "business.site",
    "godaddysites.com",
    "myshopify.com",
    "square.site",
    "squarespace.com",
    "webflow.io",
    "weebly.com",
    "wixsite.com",
    "wordpress.com",
)
# These give each firm a path of its own instead of a name in front.
_SITE_PATHS = re.compile(
    r"(?:sites\.google\.com/(?:view|site|a)|squareup\.com/store)/[^/]", re.IGNORECASE
)
_YP_PATH = re.compile(r"^/[A-Za-z0-9._~%-]+/mip/[A-Za-z0-9][A-Za-z0-9._~%-]*/?$")
_BBB_PATH = re.compile(
    r"^/us/[a-z]{2}/[A-Za-z0-9._~%-]+/profile/"
    r"[A-Za-z0-9._~%-]+/[A-Za-z0-9][A-Za-z0-9._~%-]*/?$"
)
_BBB_SEARCH_PATH = re.compile(r"^/us/[a-z]{2}/[^/]+/profile/[^/]+/[^/]+/?$")
_FOUND = r"(?:results?|match(?:es)?|listings?|business(?:es)?|companies)\b"
_KIND = r"(?:(?:exact|matching|search|business) )*"
_NO_RESULTS = re.compile(
    rf"(?<![\d.,])\b(?:no|0|zero) {_KIND}{_FOUND}"
    rf"|(?:\bnot|n['\u2019]t|\bunable to) (?:find|locate|match|return) "
    rf"(?:(?:any|a)\b[^.!?]{{0,60}}?|{_KIND}){_FOUND}"
    rf"(?![^.!?]{{0,60}}\?)|\bnothing (?:was )?found\b",
    re.IGNORECASE,
)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned or None


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _strings(value: object) -> list[str]:
    return [item for item in (_text(item) for item in _as_list(value)) if item]


def _unique_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def states_no_results(soup: BeautifulSoup, profile_links: str) -> bool:
    """Whether the page itself says it found nothing. Links to profiles contradict that."""
    if soup.select_one(profile_links) is not None:
        return False
    for tag in soup(["script", "style", "noscript", "template", "title"]):
        tag.decompose()
    return _NO_RESULTS.search(_clean_text(soup) or "") is not None


def unread_search(name: str) -> UpstreamError:
    return UpstreamError(
        f"{name} returned a search page that could not be read. "
        "This is not evidence that no business matches"
    )


def skipped_note(skipped: int, what: str = "listings on this page") -> dict[str, JsonValue]:
    return {"note": f"{skipped} {what} could not be read and are left out."} if skipped else {}


def company_site(
    printed: object, own_hosts: Iterable[str] = ()
) -> tuple[str | None, str | None]:
    """The company's own site and, apart from it, a page about the company on another site.

    A review site, a social network, a map or a business directory is no site of the company. Nor is
    a page of the directory that prints the link. Pass its hosts in ``own_hosts``.
    """
    text = _text(printed)
    site = host(text) if text else None
    # A mail address is no site, although its domain can be read like one.
    if text is None or site is None or "@" in text.partition("://")[2].partition("/")[0] or (
        "://" not in text and "@" in text.partition("/")[0]
    ):
        return None, None
    if _is_under(site, _SITE_BUILDERS) and site not in _SITE_BUILDERS:
        return text, None
    if _SITE_PATHS.match(site + urlsplit(text if "://" in text else f"//{text}").path):
        return text, None
    listed = site in {host(name) for name in own_hosts} or _is_under(site, _DIRECTORY_SITES)
    return (None, text) if listed or _is_platform_host(site) else (text, None)


def website_note(fields: Mapping[str, Any]) -> str | None:
    """What to know when the printed website is anything but one plain address."""
    if not fields["website_text"]:
        return None
    return _MORE_TEXT if fields["website"] else _NO_ADDRESS


def website_texts_note(rows: list[dict[str, Any]]) -> list[str]:
    notes = Counter(filter(None, map(website_note, rows)))
    return [f"{count} of {len(rows)} listings: {note}" for note, count in notes.items()]


def _linked_site(
    links: Iterable[object], name: str | None, own_pages: re.Pattern[str]
) -> tuple[dict[str, JsonValue], str | None]:
    """The first link to a site of the company, or else what the other links hold.

    The second value is a page that the directory itself made, when no site was found.
    """
    kept: dict[str, JsonValue] = dict.fromkeys(("website", "web_page", "website_text"))
    made = None
    for link in links:
        text = _text(link)
        if text is None or _NO_SITE_LINK.match(text):
            continue
        if own_pages.search(host(text) or ""):
            made = made or text
            continue
        fields = site_fields(text, name)
        if fields["website"]:
            return fields, None
        kept = {key: kept[key] or value for key, value in fields.items()}
    return kept, made


def _is_under(site: str, names: Iterable[str]) -> bool:
    return any(site == name or site.endswith(f".{name}") for name in names)


class _PageOptions(Protocol):
    limit: int
    page: int


def more_pages(
    html: str, name: str, asked: _PageOptions, most: int, read: int, total: int | None = None
) -> tuple[str | None, bool, list[str]]:
    """The next page if there is one, whether rows of this page were cut, and what to tell.

    The page itself must link to the next one. The count of a page without any such links tells
    it too: every page before this one showed at least as many listings, except on the last page.
    Then the next page is empty.
    """
    page = asked.page
    if asked.limit < read:
        return None, True, [
            f"This {name} page holds {read} listings and limit kept {asked.limit}. Raise limit, to "
            f"{most} at most, before you ask for the next page. That page does not repeat the "
            "others."
        ]
    soup = BeautifulSoup(html, "html.parser")
    links = [urlsplit(str(link.get("href"))) for link in soup.select("a[href]")]
    numbers = {
        number
        for link in links
        if link.path in ("", "/search") and (held := parse_qs(link.query))
        for number in (*held.get("page", ()), *held.get("p", ()))
    }
    counted = total is not None and 0 < read * page < total
    more = str(page + 1) in numbers or (counted and (page == 1 or not numbers))
    if not more:
        if total is not None and read < total:
            return None, False, [
                f"{name} counts {total:,} results. This page shows {read} of them."
            ]
        return None, False, []
    if page >= _LAST_PAGE:
        return None, False, [f"{name} has more pages. No page after {page} can be asked."]
    return str(page + 1), False, [f"{name} has more pages. This is page {page} only."]


def joined_note(told: Iterable[str], *others: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """One note of everything that a reader must know, or nothing."""
    texts = [str(other["note"]) for other in others if other.get("note")]
    return {"note": " ".join([*texts, *told])} if texts or [*told] else {}


def _coordinate(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _clean_text(element: Tag | None) -> str | None:
    return _text(element.get_text(" ", strip=True)) if element is not None else None


def _address_text(address: object) -> tuple[str | None, dict[str, str | None]]:
    if isinstance(address, str):
        text = _text(address)
        return text, {}
    data = _as_dict(address)
    street = _text(data.get("streetAddress"))
    locality = _text(data.get("addressLocality"))
    region = _text(data.get("addressRegion"))
    postal = _text(data.get("postalCode"))
    country = _text(data.get("addressCountry"))
    parts = [part for part in (street, locality, region, postal, country) if part]
    formatted = ", ".join(parts) if parts else None
    return formatted, {
        "city": locality,
        "state": region,
        "postal_code": postal,
        "country": country,
    }


def _json_ld(html: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    values: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            payload = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict):
                values.append(cast(dict[str, Any], item))
    return values


def _is_business_ld(item: dict[str, Any]) -> bool:
    kind = item.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return any(
        isinstance(value, str)
        and (value.endswith("LocalBusiness") or value.endswith("/Restaurant"))
        for value in kinds
    )


def _is_challenge(result: HttpResult) -> bool:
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


async def _read(
    http: HttpGateway,
    provider: str,
    url: str,
    *,
    hosts: tuple[str, ...],
    params: Mapping[str, str] | None = None,
    warmup_url: str | None = None,
    browser: bool = False,
) -> HttpResult:
    async def read() -> HttpResult:
        result = await http.get(url, allowed_hosts=hosts, params=params, browser=browser)
        if _is_challenge(result):
            raise UpstreamRejected(
                f"{provider} returned a Cloudflare challenge; the page could not be read",
                upstream_status=result.status_code or 403,
            )
        return result

    if warmup_url is None:
        result = await read()
    else:
        try:
            with replaceable():
                result = await read()
        except UpstreamRejected:
            if _is_challenge(await http.get(warmup_url, allowed_hosts=hosts, browser=browser)):
                raise
            result = await read()
    ensure_success(result, provider=provider)
    return result


class YellowPagesSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="Business name or category, e.g. 'coffee' or 'Magnolia Cafe'.",
    )
    location: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City, state or postal code, e.g. 'Austin, TX'.",
    )
    limit: int = Field(default=10, ge=1, le=30, description="Maximum search cards to return.")
    page: int = Field(default=1, ge=1, le=50, description="1-indexed search result page.")


class YellowPagesProfileOptions(BaseModel, extra="forbid"):
    url: str = Field(
        min_length=1,
        max_length=500,
        description="Exact Yellow Pages business URL returned by businesses.search.",
    )

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in _YELLOWPAGES_HOSTS
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or not _YP_PATH.fullmatch(parsed.path)
        ):
            raise ValueError("Use an exact https://www.yellowpages.com/.../mip/... URL")
        return "https://www.yellowpages.com" + parsed.path.rstrip("/")


class BBBOptionsMixin(BaseModel):
    query: str = Field(min_length=2, max_length=120, description="Business name or category.")
    location: str | None = Field(
        default=None, min_length=2, max_length=80, description="City, state or postal code."
    )
    limit: int = Field(default=10, ge=1, le=25, description="Maximum search cards to return.")
    page: int = Field(default=1, ge=1, le=50, description="1-indexed search result page.")


class BBBSearchOptions(BBBOptionsMixin, extra="forbid"):
    pass


class BBBProfileOptions(BaseModel, extra="forbid"):
    url: str = Field(
        min_length=1,
        max_length=500,
        description="Exact BBB business profile URL returned by businesses.search.",
    )

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in _BBB_HOSTS
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or not _BBB_PATH.fullmatch(parsed.path)
        ):
            raise ValueError("Use an exact https://www.bbb.org/us/.../profile/... URL")
        return "https://www.bbb.org" + parsed.path.rstrip("/")


def _yp_slug(url: str) -> str:
    return urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]


def _bbb_slug(url: str) -> str:
    return urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]


def _yp_profile_url(href: str) -> str | None:
    parsed = urlsplit(href)
    if parsed.scheme and parsed.hostname not in _YELLOWPAGES_HOSTS:
        return None
    path = parsed.path
    if not _YP_PATH.fullmatch(path):
        return None
    return "https://www.yellowpages.com" + path.rstrip("/")


def _bbb_profile_url(href: str) -> str | None:
    parsed = urlsplit(href)
    if parsed.scheme and parsed.hostname not in _BBB_HOSTS:
        return None
    path = parsed.path
    if not _BBB_SEARCH_PATH.fullmatch(path):
        return None
    return "https://www.bbb.org" + path.rstrip("/")


def _parse_yp_search(html: str) -> tuple[list[dict[str, Any]], int]:
    """Return the readable listings and how many could not be read."""
    soup = BeautifulSoup(html, "html.parser")
    records: list[dict[str, Any]] = []
    cards = soup.select("div.result")
    for card in cards:
        name_tag = card.select_one("a.business-name")
        if name_tag is None:
            continue
        name = _clean_text(name_tag)
        href = name_tag.get("href")
        profile_url = _yp_profile_url(href if isinstance(href, str) else "")
        if not name or profile_url is None:
            continue
        street = _clean_text(card.select_one(".street-address"))
        locality = _clean_text(card.select_one(".locality"))
        address = ", ".join(part for part in (street, locality) if part) or None
        phone = _clean_text(card.select_one(".phones")) or _clean_text(
            card.select_one(".phone")
        )
        website_tag = card.select_one("a.track-visit-website")
        site, directory_page = _linked_site(
            [website_tag and website_tag.get("href")], name, _YP_OWN_PAGES
        )
        categories = [
            text
            for tag in card.select(".categories a")
            if (text := _clean_text(tag)) is not None
        ]
        years = _clean_text(card.select_one(".years-in-business"))
        reviews_text = _clean_text(card.select_one(".ratings"))
        reviews = None
        if reviews_text:
            digits = re.sub(r"[^\d]", "", reviews_text)
            reviews = int(digits) if digits else None
        rating = None
        rating_tag = card.select_one(".result-rating")
        if rating_tag is not None:
            words = [str(c) for c in (rating_tag.get("class") or [])]
            mapping = {"one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0, "five": 5.0}
            found = [mapping[word] for word in words if word in mapping]
            if found:
                rating = found[0]
        records.append(
            {
                "slug": _yp_slug(profile_url),
                "name": name,
                "address": address,
                "phone": phone,
                **site,
                "directory_page": directory_page,
                "categories": categories,
                "years_in_business": years,
                "rating": rating,
                "reviews": reviews,
                "url": profile_url,
            }
        )
    if not records and (cards or not states_no_results(soup, "a[href*='/mip/']")):
        raise unread_search("Yellow Pages")
    return records, len(cards) - len(records)


def _parse_yp_profile(html: str, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    business = next((item for item in _json_ld(html) if _is_business_ld(item)), None)
    if business is not None:
        name = _text(business.get("name"))
        if not name:
            raise UpstreamError("Yellow Pages profile is missing a business name")
        address, address_parts = _address_text(business.get("address"))
        phone = _text(business.get("telephone"))
        website = _text(business.get("url"))
        description = _text(business.get("description"))
        email = _text(business.get("email"))
        if email and email.startswith("mailto:"):
            email = _text(email.removeprefix("mailto:"))
        rating_obj = _as_dict(business.get("aggregateRating"))
        rating_value = _coordinate(rating_obj.get("ratingValue"))
        rating = rating_value
        review_count = rating_obj.get("reviewCount")
        reviews = int(review_count) if isinstance(review_count, (int, float)) else None
        founding = _text(business.get("foundingDate"))
        hours: list[str] = []
        opening = business.get("openingHours")
        if isinstance(opening, str):
            hours = [opening]
        elif isinstance(opening, list):
            hours = _strings(opening)
        geo = _as_dict(business.get("geo"))
        lat = geo.get("latitude")
        lng = geo.get("longitude")
    else:
        name_tag = soup.select_one("h1") or soup.select_one(".business-name")
        name = _clean_text(name_tag)
        # A block page or an error page has a heading too.
        if not name or soup.select_one(".phone, .categories") is None:
            raise UpstreamError(
                "Yellow Pages profile layout changed or the business record is missing"
            )
        address = None
        address_parts = {}
        phones_tag = soup.select_one(".phone")
        phone = _clean_text(phones_tag)
        website = None
        description = None
        email = None
        rating = None
        reviews = None
        founding = None
        hours = []
        lat = lng = None
    categories = _unique_strings(
        [text for tag in soup.select(".categories a") if (text := _clean_text(tag)) is not None]
    )
    if not categories:
        raw_categories = _clean_text(soup.select_one(".categories"))
        if raw_categories:
            categories = [raw_categories]
    years_tag = soup.select_one(".years-in-business")
    years = _clean_text(years_tag)
    phone_tags = [
        text for tag in soup.select(".phone") if (text := _clean_text(tag)) is not None
    ]
    phones: list[str] = []
    for value in [phone, *phone_tags]:
        if value and value not in phones:
            phones.append(value)
    emails = [email] if email else []
    for link in soup.select("a[href^='mailto:']"):
        href = link.get("href")
        if isinstance(href, str):
            value = _text(href.removeprefix("mailto:"))
            if value and value not in emails:
                emails.append(value)
    site_tag = soup.select_one("a.track-visit-website")
    fields, directory_page = _linked_site(
        [website, site_tag and site_tag.get("href")], name, _YP_OWN_PAGES
    )
    social_links: list[dict[str, str]] = []
    for link in soup.select("a[href]"):
        href = link.get("href")
        if not isinstance(href, str):
            continue
        site = urlsplit(href).hostname or ""
        if any(
            site.endswith(domain)
            for domain in ("facebook.com", "instagram.com", "twitter.com", "x.com", "yelp.com")
        ) and all(item["url"] != href for item in social_links):
            social_links.append({"label": site, "url": href})
    return {
        "slug": _yp_slug(url),
        "name": name,
        "url": url,
        "address": address,
        "location": ", ".join(
            part for part in (address_parts.get("city"), address_parts.get("state")) if part
        )
        or address,
        "city": address_parts.get("city"),
        "state": address_parts.get("state"),
        "postal_code": address_parts.get("postal_code"),
        "country": address_parts.get("country"),
        "latitude": _coordinate(lat),
        "longitude": _coordinate(lng),
        "phone": phones[0] if phones else None,
        "phones": phones,
        "emails": emails,
        **fields,
        "directory_page": directory_page,
        "website_note": " ".join(
            filter(None, (directory_page and _YP_NO_WEBSITE, website_note(fields)))
        )
        or None,
        "description": description,
        "categories": categories,
        "hours": hours,
        "rating": rating,
        "review_count": reviews,
        "founding_date": founding,
        "years_in_business": years,
        "social_links": social_links,
    }


class YellowPagesAdapter(SourceAdapter):
    provider_id = "yellowpages"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search", "profiles.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Yellow Pages Business Directory",
            description=(
                "Search Yellow Pages public business listings and read business profiles with "
                "phone, address, website, categories, hours, ratings and firmographics."
            ),
            homepage="https://www.yellowpages.com",
            license=(
                "Yellow Pages public directory listings; verify current terms and treat listed "
                "details as directory claims, not independently verified facts"
            ),
            attribution="Yellow Pages",
            capabilities=(
                CapabilityDescriptor(
                    id="businesses.search",
                    summary=(
                        "Search one page of Yellow Pages business listings by name or category."
                    ),
                    input_model=YellowPagesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="profiles.get",
                    summary="Read a Yellow Pages business profile by exact URL.",
                    input_model=YellowPagesProfileOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search":
            search = cast(YellowPagesSearchOptions, options)
            params = {"search_terms": search.query}
            if search.location:
                params["geo_location_terms"] = search.location
            if search.page > 1:
                params["page"] = str(search.page)
            result = await _read(
                self._http,
                self.provider_id,
                "https://www.yellowpages.com/search",
                hosts=_YELLOWPAGES_HOSTS,
                params=params,
            )
            found, skipped = _parse_yp_search(result.text)
            records = found[: search.limit]
            following, cut, told = more_pages(
                result.text, "Yellow Pages", search, 30, len(found)
            )
            made = sum(bool(row["directory_page"]) for row in records)
            primitives: list[Primitive] = []
            for row in records:
                name = str(row["name"])
                slug = str(row["slug"])
                address = _text(row.get("address"))
                categories = _strings(row.get("categories"))
                attributes = {
                    key: value
                    for key, value in row.items()
                    if key
                    in (
                        "slug",
                        "phone",
                        "categories",
                        "years_in_business",
                        "rating",
                        "reviews",
                        "address",
                        "website",
                        "website_text",
                        "directory_page",
                        "web_page",
                    )
                    and value is not None
                }
                primitives.append(
                    Organization(
                        id=primitive_id(self.provider_id, slug),
                        provider=self.provider_id,
                        title=name,
                        name=name,
                        url=str(row["url"]),
                        identifiers={"yellowpages_slug": slug},
                        headquarters=address,
                        location=address,
                        website=_text(row.get("website")),
                        industry=categories[0] if categories else None,
                        attributes=cast(dict[str, JsonValue], attributes),
                    )
                )
            return AdapterResult(
                data=cast(
                    JsonValue,
                    {
                        "query": search.query,
                        "location": search.location,
                        "page": search.page,
                        "businesses": records,
                        "count": len(records),
                        **(
                            {
                                "website_note": f"{made} of {len(records)} listings have no "
                                "website here. Their link leads to a page that Yellow Pages made "
                                "itself, which directory_page holds. It is not the site of the "
                                "business and can be about another one."
                            }
                            if made
                            else {}
                        ),
                        **({"truncated": True, "on_this_page": len(found)} if cut else {}),
                        **joined_note(
                            [*told, *website_texts_note(records)], skipped_note(skipped)
                        ),
                    },
                ),
                source_urls=[result.url],
                page=Page(next_cursor=following) if following else None,
                primitives=primitives,
                cache_ttl_seconds=86400,
            )
        if capability_id == "profiles.get":
            profile = cast(YellowPagesProfileOptions, options)
            result = await _read(
                self._http,
                self.provider_id,
                profile.url,
                hosts=_YELLOWPAGES_HOSTS,
            )
            record = _parse_yp_profile(result.text, profile.url)
            record["source_url"] = result.url
            name = str(record["name"])
            slug = str(record["slug"])
            categories = _strings(record.get("categories"))
            primitive = Organization(
                id=primitive_id(self.provider_id, slug),
                provider=self.provider_id,
                title=name,
                name=name,
                url=profile.url,
                identifiers={"yellowpages_slug": slug},
                headquarters=_text(record.get("address")),
                location=_text(record.get("location")),
                website=_text(record.get("website")),
                description=_text(record.get("description")),
                industry=categories[0] if categories else None,
                attributes=cast(dict[str, JsonValue], record),
            )
            return AdapterResult(
                data={"business": cast(JsonValue, record)},
                source_urls=[result.url],
                primitives=[primitive],
                cache_ttl_seconds=86400,
            )
        raise UpstreamError(f"Unsupported capability: {capability_id}")


def _parse_bbb_search(html: str) -> tuple[list[dict[str, Any]], int]:
    """Return the readable listings and how many could not be read."""
    soup = BeautifulSoup(html, "html.parser")
    records: list[dict[str, Any]] = []
    cards = soup.select("div.result-card")
    for card in cards:
        name_tag = card.select_one("h3.result-business-name a") or card.select_one(
            "a[href*='/profile/']"
        )
        if name_tag is None:
            continue
        name = _clean_text(name_tag)
        href = name_tag.get("href")
        profile_url = _bbb_profile_url(href if isinstance(href, str) else "")
        if not name or profile_url is None:
            continue
        category_tag = card.select_one("div.stack > p")
        raw_categories = _clean_text(category_tag) or ""
        categories = [item.strip() for item in raw_categories.split(",") if item.strip()]
        rating_tag = card.select_one(".result-rating")
        rating = _clean_text(rating_tag)
        if rating:
            rating = re.sub(r"^BBB\s+Rating:\s*", "", rating, flags=re.I).strip()
        phone_tag = card.select_one("a[href^='tel:']")
        phone = _clean_text(phone_tag)
        info_paragraphs = [
            text
            for paragraph in card.select(".result-business-info p")
            if (text := _clean_text(paragraph)) is not None
        ]
        address = " ".join(info_paragraphs) if info_paragraphs else None
        if address:
            address = re.sub(r"\s*,\s*", ", ", address)
        service_areas = [
            text
            for item in card.select(".service-area-list li")
            if (text := _clean_text(item)) is not None
        ]
        accredited = card.select_one("img.bds-accredited-seal") is not None
        records.append(
            {
                "slug": _bbb_slug(profile_url),
                "name": name,
                "url": profile_url,
                "categories": categories,
                "rating": rating,
                "accredited": accredited,
                "phone": phone,
                "address": address,
                "service_areas": service_areas,
            }
        )
    if not records and (cards or not states_no_results(soup, "a[href*='/profile/']")):
        raise unread_search("BBB")
    return records, len(cards) - len(records)


def _bbb_employees(business: dict[str, Any]) -> list[Any]:
    """BBB leaves employee out when it lists nobody. One person may come without a list."""
    people = business.get("employee")
    return people if isinstance(people, list) else [people] if people else []


def _bbb_employee_contacts(business: dict[str, Any]) -> list[dict[str, Any]]:
    contacts: list[dict[str, Any]] = []
    for index, item in enumerate(_bbb_employees(business)):
        row = _as_dict(item)
        name = _text(row.get("name"))
        if name is None:
            parts = [
                _text(row.get("honorificPrefix")),
                _text(row.get("givenName")),
                _text(row.get("familyName")),
            ]
            name = " ".join(part for part in parts if part) or None
        if not name:
            continue
        contacts.append(
            {
                "id": f"{_text(business.get('name')) or 'business'}:{index}",
                "name": name,
                "position": _text(row.get("jobTitle")),
                "email": _text(row.get("email")),
                "phone": _text(row.get("telephone")),
            }
        )
    return contacts


def _bbb_website(soup: BeautifulSoup, business: dict[str, Any]) -> dict[str, JsonValue]:
    """The company's own site, or else the page on another site that its link leads to."""
    links = [
        link.get("href")
        for link in soup.find_all("a", href=True)
        if (_clean_text(link) or "").casefold() in {"visit website", "business website"}
    ]
    name = _text(business.get("name"))
    fields, _ = _linked_site([*links, business.get("url")], name, _BBB_OWN_PAGES)
    if fields["website"]:
        return fields
    # Other text here can be the name of an account.
    also = [raw for raw in _strings(business.get("sameAs")) if re.match("https?://", raw)]
    found, _ = _linked_site(also, name, _BBB_OWN_PAGES)
    if found["website"]:
        return found
    # social_links holds these too, so a page on another site needs no second place.
    return {**fields, "website_text": fields["website_text"] or found["website_text"]}


def _parse_bbb_profile(html: str, url: str) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    values = _json_ld(html)
    business = next((item for item in values if _is_business_ld(item)), None)
    if business is None:
        raise UpstreamError("BBB profile layout changed or the business record is missing")
    name = _text(business.get("name")) or _text(business.get("legalName"))
    if not name:
        raise UpstreamError("BBB profile is missing a business name")
    address, address_parts = _address_text(business.get("address"))
    geo = _as_dict(business.get("geo"))
    lat = geo.get("latitude")
    lng = geo.get("longitude")
    properties = {
        _text(_as_dict(item).get("name")) or "": _text(_as_dict(item).get("value"))
        for item in _as_list(business.get("additionalProperty"))
    }
    certification = _as_dict(
        _as_list(business.get("hasCertification"))[0]
        if _as_list(business.get("hasCertification"))
        else {}
    )
    accredited = bool(
        certification.get("name")
        or _text(properties.get("BBB Accreditation")) == "BBB Accredited Business"
    )
    categories: list[str] = []
    breadcrumb_names: list[str] = []
    for item in values:
        if item.get("@type") != "BreadcrumbList":
            continue
        for part in _as_list(item.get("itemListElement")):
            entry = _as_dict(part)
            item_obj = _as_dict(entry.get("item"))
            label = _text(item_obj.get("name"))
            if label:
                breadcrumb_names.append(label)
    if len(breadcrumb_names) >= 3:
        categories = [breadcrumb_names[-2]] if breadcrumb_names[-2] not in {"Home"} else []
    category_slug = _text(urlsplit(url).path.split("/profile/")[-1].split("/")[0])
    contacts = _bbb_employee_contacts(business)
    social_links = [
        link
        for link in _strings(business.get("sameAs"))
        if link.startswith(("http://", "https://"))
    ]
    site = _bbb_website(BeautifulSoup(html, "html.parser"), business)
    founding = _text(business.get("foundingDate"))
    record: dict[str, Any] = {
        "slug": _bbb_slug(url),
        "name": name,
        "legal_name": _text(business.get("legalName")),
        "url": _text(business.get("@id")) or url,
        "address": address,
        "location": ", ".join(
            part for part in (address_parts.get("city"), address_parts.get("state")) if part
        )
        or address,
        "city": address_parts.get("city"),
        "state": address_parts.get("state"),
        "postal_code": address_parts.get("postal_code"),
        "country": address_parts.get("country"),
        "latitude": _coordinate(lat),
        "longitude": _coordinate(lng),
        "phone": _text(business.get("telephone")),
        **site,
        "website_note": website_note(site),
        "description": _text(business.get("description")),
        "founding_date": founding,
        "categories": categories,
        "category_slug": category_slug.replace("-", " ") if category_slug else None,
        "breadcrumb": breadcrumb_names,
        "rating": _text(properties.get("BBB Rating")),
        "accredited": accredited,
        "accreditation_status": _text(certification.get("certificationStatus")),
        "accreditation_valid_from": _text(certification.get("validFrom")),
        "complaints_last_3_years": _text(
            properties.get("BBB Complaints Filed in Last 3 Years")
        ),
        "customer_reviews": _text(properties.get("BBB Customer Reviews")),
        "social_links": social_links,
        "contacts": contacts,
    }
    return record, contacts, len(_bbb_employees(business)) - len(contacts)


class BBBAdapter(SourceAdapter):
    provider_id = "bbb"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search", "profiles.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Better Business Bureau Directory",
            description=(
                "Search Better Business Bureau public business listings and read profiles with "
                "address, phone, accreditation, ratings, categories and listed principals."
            ),
            homepage="https://www.bbb.org",
            license=(
                "Better Business Bureau public directory listings; verify current terms and "
                "treat ratings, accreditation and listed contacts as directory claims"
            ),
            attribution="Better Business Bureau (BBB)",
            capabilities=(
                CapabilityDescriptor(
                    id="businesses.search",
                    summary="Search one page of BBB business listings by name or category.",
                    input_model=BBBSearchOptions,
                ),
                CapabilityDescriptor(
                    id="profiles.get",
                    summary="Read a BBB business profile by exact URL.",
                    input_model=BBBProfileOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search":
            search = cast(BBBSearchOptions, options)
            params = {"find_country": "USA", "find_text": search.query}
            if search.location:
                params["find_loc"] = search.location
            if search.page > 1:
                params["page"] = str(search.page)
            result = await _read(
                self._http,
                self.provider_id,
                "https://www.bbb.org/search",
                hosts=_BBB_HOSTS,
                browser=True,
                params=params,
                warmup_url="https://www.bbb.org/",
            )
            found, skipped = _parse_bbb_search(result.text)
            records = found[: search.limit]
            following, cut, told = more_pages(result.text, "BBB", search, 25, len(found))
            primitives: list[Primitive] = []
            for row in records:
                name = str(row["name"])
                slug = str(row["slug"])
                address = _text(row.get("address"))
                categories = _strings(row.get("categories"))
                attributes = {
                    key: value
                    for key, value in row.items()
                    if key
                    in (
                        "slug",
                        "phone",
                        "categories",
                        "rating",
                        "accredited",
                        "address",
                        "service_areas",
                    )
                    and value is not None
                }
                primitives.append(
                    Organization(
                        id=primitive_id(self.provider_id, slug),
                        provider=self.provider_id,
                        title=name,
                        name=name,
                        url=str(row["url"]),
                        identifiers={"bbb_slug": slug},
                        headquarters=address,
                        location=address,
                        industry=categories[0] if categories else None,
                        attributes=cast(dict[str, JsonValue], attributes),
                    )
                )
            return AdapterResult(
                data=cast(
                    JsonValue,
                    {
                        "query": search.query,
                        "location": search.location,
                        "page": search.page,
                        "businesses": records,
                        "count": len(records),
                        **({"truncated": True, "on_this_page": len(found)} if cut else {}),
                        **joined_note(told, skipped_note(skipped)),
                    },
                ),
                source_urls=[result.url],
                page=Page(next_cursor=following) if following else None,
                primitives=primitives,
                cache_ttl_seconds=86400,
            )
        if capability_id == "profiles.get":
            profile = cast(BBBProfileOptions, options)
            result = await _read(
                self._http,
                self.provider_id,
                profile.url,
                hosts=_BBB_HOSTS,
                browser=True,
                warmup_url="https://www.bbb.org/",
            )
            record, contacts, skipped = _parse_bbb_profile(result.text, profile.url)
            record["source_url"] = result.url
            name = str(record["name"])
            slug = str(record["slug"])
            categories = _strings(record.get("categories"))
            profile_primitives: list[Primitive] = [
                Organization(
                    id=primitive_id(self.provider_id, slug),
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    url=str(record.get("url") or profile.url),
                    identifiers={"bbb_slug": slug},
                    headquarters=_text(record.get("address")),
                    location=_text(record.get("location")),
                    website=_text(record.get("website")),
                    description=_text(record.get("description")),
                    industry=categories[0] if categories else _text(record.get("category_slug")),
                    attributes=cast(dict[str, JsonValue], record),
                )
            ]
            for index, contact in enumerate(contacts):
                contact_name = str(contact["name"])
                role = _text(contact.get("position"))
                attributes = {
                    key: value
                    for key, value in contact.items()
                    if key in ("position", "email", "phone") and value is not None
                }
                profile_primitives.append(
                    Person(
                        id=primitive_id(self.provider_id, f"{slug}:{index}"),
                        provider=self.provider_id,
                        title=contact_name,
                        name=contact_name,
                        url=str(record.get("url") or profile.url),
                        identifiers={"bbb_slug": slug},
                        roles=[role] if role else [],
                        affiliations=[name],
                        attributes=cast(dict[str, JsonValue], attributes),
                    )
                )
            return AdapterResult(
                data=cast(
                    JsonValue,
                    {
                        "business": record,
                        "contacts": contacts,
                        **skipped_note(skipped, "listed people"),
                    },
                ),
                source_urls=[result.url],
                primitives=profile_primitives,
                cache_ttl_seconds=86400,
            )
        raise UpstreamError(f"Unsupported capability: {capability_id}")
