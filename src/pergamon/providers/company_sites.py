"""One company's own public website, read on request for software signs and stated facts.

Software is found only by comparing the host and path of links, forms, frames, scripts and the
addresses in the page's own data with a list of known customer addresses. Page text is never
searched for a product name. Facts are exact sentences of the company, with the number it wrote and
nothing worked out from it.

The reader uses its own client name, asks once for each page and stops at the first refusal. A page
it could not read is always reported and never counts as nothing found.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from importlib.resources import files
from itertools import pairwise, takewhile
from typing import Annotated, Any, Literal, cast
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    NetworkRefused,
    UnsafeUpstreamURL,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, HttpResult, named_wait, note_held, note_unread
from pergamon.primitives import Entity, Observation, Primitive
from pergamon.providers.base import SourceAdapter


def _load(name: str) -> dict[str, Any]:
    text = files("pergamon.data").joinpath(f"company_sites_{name}.json").read_text("utf-8")
    return cast("dict[str, Any]", json.loads(text))


_SIGNS = _load("signatures")
_WORDS = _load("words")
_PRODUCTS: list[dict[str, Any]] = _SIGNS["products"]
_NOT_COVERED: list[dict[str, Any]] = _SIGNS["not_covered"]

_MAX_BYTES = 4_000_000
_SECONDS = 30.0
_PAGE_SECONDS = 10.0
_GAP = 1.0
# Always the plain client name, even when settings name another one.
_CLIENT = str(Settings.model_fields["user_agent"].default)
_HOPS = 5
_REMEMBER_REFUSAL = 3600.0
_REFUSALS = frozenset({401, 403, 407, 418, 429, 451, 999})
_LICENSE = (
    "Each website belongs to its company and keeps its own terms. Quote briefly and link the page."
)
# A page on one of these belongs to the platform, not to the company.
_SHARED_SITES = re.compile(
    r"(?:^|\.)(?:bbb\.org|bing\.com|facebook\.com|github\.com|google\.com|indeed\.com"
    r"|instagram\.com|linkedin\.com|nextdoor\.com|pinterest\.com|reddit\.com|tiktok\.com"
    r"|twitter\.com|wikipedia\.org|x\.com|yellowpages\.com|yelp\.com|youtube\.com)$"
)
# Outside links that are never a portal or booking tool.
_NOISE = re.compile(
    _SHARED_SITES.pattern
    + r"|(?:^|\.)(?:formsubmit\.co|apple\.com|doubleclick\.net|googletagmanager\.com"
    r"|aweber\.com|eepurl\.com|gstatic\.com|list-manage\.com|parastorage\.com|recaptcha\.net|vimeo\.com|wa\.me|wordpress\.org)$"
)
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")

_PARKING_HOSTS = re.compile(
    r"(?:^|\.)(?:above\.com|afternic\.com|atom\.com|bodis\.com|dan\.com|expireddomains\.com"
    r"|domainmarket\.com|hugedomains\.com|parkingcrew\.net|parklogic\.com|sedo\.com|sedoparking\.com"
    r"|undeveloped\.com|unstoppabledomains\.com)$"
)
# Homes for sale on a website are no domain for sale.
_PARKED = re.compile(
    r"\bdomain(?: name)?(?: [\w-]+\.[a-z]{2,})? (?:(?:is|may be|has)(?: \w+)? )?"
    r"(?:for sale|parked|expired|available for purchase)\b"
    r"|\b(?:[\w-]+\.[a-z]{2,}|this (?:web ?)?site) (?:is|may be) (?:for sale|parked)\b"
    r"|buy this domain|parked (?:free|domain)|domain parking|parked courtesy of"
    r"|\bdomain (?:has been |is |was )?(?:recently |newly )?registered\b"
    r"|\bbeen (?:recently |newly |just )registered (?:with|at|by|through)\b",
    re.IGNORECASE,
)
# A domain seller's page forwards by a script and leaves no text or link.
_PARKED_CODE = re.compile(
    rb"location(?:\.href)?\s*=\s*[\"']/lander\b|parking-lander|window\.park\s*=|[?&]ch=1&js="
    rb"|sedoparking|parkingcrew|/parking\.php",
    re.IGNORECASE,
)
_SERVER_PAGE = re.compile(
    r"welcome to nginx|apache2? .{0,20}default page|it works!|^index of /|account (?:has been "
    r")?suspended|default web ?site page",
    re.IGNORECASE,
)
_SOON = re.compile(r"future home of|under construction|coming soon", re.IGNORECASE)
_BOT_CHECK = re.compile(
    r"^\W*(?:just a moment|attention required|access (?:to this page has been )?denied|pardon our "
    r"interruption|security check|robot challenge|are you (?:a robot|human)|one moment, please"
    r"|verify(?:ing)? (?:that )?you are (?:a )?human|(?:human|bot) verification"
    r"|checking your browser)",
    re.IGNORECASE,
)
# What a firewall says when it answers with status 200.
_BLOCKED = re.compile(
    r"you (?:have been|are|were) blocked"
    r"|(?:request|requested url|access|visit) (?:has been |was |is )?(?:blocked|rejected|denied"
    r"|forbidden)\b"
    r"|access to this (?:web ?)?(?:site|page|service) (?:has been|is|was) (?:limited|blocked|denied"
    r"|restricted)",
    re.IGNORECASE,
)
_BOT_CHECK_URL = re.compile(r"captcha-delivery\.com|_Incapsula_Resource|sgcaptcha|/px/captcha")

_AVOID = re.compile(
    r"\b(?:articles?|author|blog|cart|cookies?|feed|glossary|log ?out|news"
    r"|press(?! brakes?\b)|privacy|tag|terms|wp admin|wp json|wp login)\b"
)
# Pages that hold no fact about a company.
_NO_FACTS = re.compile(
    r"\b(?:log ?in|sign ?(?:in|up)|accounts?|register|search|checkout|wish ?list"
    r"|gift (?:cards?|certificates?)|password|sitemap|site map|accessibility)\b"
)
_FILE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|jpe?g|png|gif|webp|svg|mp4|ics)$", re.IGNORECASE
)
# Names below a site that lead into a program and to no page about the company.
_PROGRAM = re.compile(r"\b(?:app|login|portal|my|mail|shop|store|secure|staging|dev|status)\b")
_TRUST_CENTER = re.compile(
    r"\b(?:trust|security) (?:cent(?:er|re)|portal|hub|page)\b|^trust\b", re.IGNORECASE
)
_TRUST_VENDORS = re.compile(
    r"(?:^|\.)(?:trust\.page|trustpage\.com|safebase\.(?:io|us)|trust\.vanta\.com|conveyor\.com"
    r"|whistic\.com|trustarc\.com|trustcloud\.ai|anecdotes\.ai)$"
    r"|^(?:app|trust)\.(?:drata|vanta|secureframe|sprinto|scrut|thoropass)\.(?:com|io)$"
)
# Pages that often hold a fact about a company although their name does not say which.
_GENERAL_PAGES = re.compile(
    r"\b(?:about|faqs?|frequently asked questions|history|story|heritage|careers?|jobs|join"
    r"|team|services?|locations?|contact|why|who we are|what we do|company|certifi\w+|quality"
    r"|facilit\w+|capabilities)\b"
)
_PAGE_SCORES = {"login": 6, "portal": 5, "booking": 4, "payment": 3, "listings": 3}

_REASONS = {
    "refused": "the site refused the request",
    "bot_check": "the site asked for proof of a human visitor",
    "script_only": "the page is drawn by scripts and has almost no text to read",
    "empty_page": "the page has almost no text",
    "not_found": "the page does not exist",
    "server_error": "the site had a server error",
    "wait": "the site asked for a pause",
    "timeout": "the site was too slow",
    "too_large": "the page is over 4 MB",
    "not_html": "the address is not a web page",
    "dns": "no address was found for its name",
    "tls": "the secure connection failed",
    "connection_failed": "the connection failed",
    "network_blocked": "the network or proxy on this machine blocked the request",
    "private_address": "the address is not on the public internet or uses an unusual port",
    "http_only": "the site works only at an http address without encryption, and only encrypted "
    "https addresses are opened",
    "redirect_loop": "the address keeps redirecting",
    "moved": "the address leads to another site",
    "parked": "the domain is parked or for sale",
    "placeholder": "the site is a placeholder",
    "page_limit": "the page limit was reached",
    "time_limit": "the time limit was reached",
    "after_refusal": "the site had already refused a page",
    "document": "documents are not opened",
    "script_link": "a login or booking button names no address that can be opened",
    "trust_center": "a trust centre at another address is linked and was not opened",
}
_DEAD = frozenset({"dns", "tls", "connection_failed"})
# Faults of one name of a site. The other of example.com and www.example.com may work.
_OTHER_NAME_MAY_WORK = _DEAD | {"timeout", "not_found", "server_error"}
# After one of these no more pages of the site are asked for.
_STOPS = frozenset({"refused", "bot_check", "after_refusal", "time_limit", "wait"})
# The page can answer another time, or answers other readers. An answer without it has a hole.
_NOT_NOW = _DEAD | _STOPS | {"timeout", "server_error", "network_blocked"}
# Reasons that leave no doubt about what the page offered.
_SETTLED = frozenset({"not_found", "leaves_site"})

_CANNOT_PROVE = (
    "Page text and program code are not searched for product names. A sign shows a public link "
    "on the day of the read. It does not prove who pays for the product, and a franchise site can "
    "show the franchisor's system. A miss never means the company uses no software."
)
_CLAIM_NOTE = (
    "These are the company's own words and nobody checked them. A certificate claim is not a "
    "certificate. Look it up with the certifying body. The number is only what the sentence says. "
    "A bare number from 1900 to 2099 is read as a year. Unusual wording can be missed. A sentence "
    "may name a person. comparison keeps over, at least, up to and nearly apart. relation says "
    "that the company owns, manages or leases what is counted, and scope names the one office or "
    "place of the number. as_of is the day the sentence gives for it. Each of these is null if "
    "the sentence does not clearly say it. Null means not stated and never no. Family owned "
    "tells who owns the company and sets no relation. page_date is the day the page gives for "
    "itself."
)

Category = Literal[
    "property_management",
    "community_association",
    "vacation_rental",
    "hotel",
    "moving",
    "waste",
    "field_service",
    "construction",
    "court_booking",
    "flight_school",
    "truck_repair",
    "machine_shop",
    "fitness",
    "flooring",
    "health_records",
    "restaurant",
    "boat_rental",
    "it_services",
    "payments",
]
Topic = Literal[
    "units_managed",
    "trucks",
    "locations",
    "technicians",
    "employees",
    "founded",
    "machines",
    "food_safety",
    "aerospace_quality",
    "security_compliance",
    "service_bays",
    "aircraft",
    "courts",
    "customers_served",
    "hotels_managed",
    "guest_rooms",
    "facility_size",
    "van_line_agent",
]
_TOPICS: tuple[Topic, ...] = Topic.__args__  # type: ignore[attr-defined]


def _host_of(address: str) -> str:
    try:
        host = urlsplit(address if "//" in address else f"//{address}").hostname or ""
        return host.rstrip(".").encode("idna").decode().lower()
    except (UnicodeError, ValueError):
        return ""


class SiteInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    domain: str = Field(
        min_length=4,
        max_length=300,
        description="The company's own website, such as example.com. Reading starts at its home "
        "page, so a path after the name is ignored. A company without a website cannot be read "
        "here. Use industry-directories listings.search or state-company-registers for its public "
        "record.",
    )
    max_pages: int = Field(
        default=5, ge=1, le=6, description="The most pages to read, home page included."
    )

    @field_validator("domain")
    @classmethod
    def _own_site(cls, value: str) -> str:
        host = "" if re.search(r"[\s@]", value) else _host_of(value)
        if not _DOMAIN.fullmatch(host):
            raise ValueError("Use a website name such as example.com")
        if _SHARED_SITES.search(host):
            raise ValueError("Use the company's own website, not a page on a shared platform")
        return host


def _has_name(value: str | None) -> str | None:
    if value is not None and not re.search(r"[^\W_]", value):
        raise ValueError("Use a product name with letters or digits")
    return value


class SoftwareInput(SiteInput):
    category: Category | None = Field(
        default=None,
        description="Look only for software of one industry. Leave out for all. Ignored when "
        "product is set.",
    )
    product: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Look for one product, such as AppFolio. A product that cannot be recognised "
        "gives not_covered without a visit to the site.",
    )

    _named = field_validator("product")(_has_name)


class ClaimsInput(SiteInput):
    topics: list[Topic] = Field(
        default_factory=list,
        max_length=18,
        description="Facts to look for. Leave out for all of them. Fewer topics find better pages.",
    )
    look_for: list[Annotated[str, Field(min_length=3, max_length=60)]] = Field(
        default_factory=list,
        max_length=6,
        description=(
            "Words to find on the site, for a service, product or industry the topics do not "
            "cover, such as vendor managed inventory or grease trap. Returns the sentences and "
            "headings that hold them, and links to a site of that name. Without topics, only "
            "these words are looked for."
        ),
    )
    limit: int = Field(default=40, ge=1, le=100, description="The most sentences to return.")

    @field_validator("look_for")
    @classmethod
    def _letters(cls, value: list[str]) -> list[str]:
        if any(len(re.findall(r"[^\W_]", words)) < 3 for words in value):
            raise ValueError("Use words with at least three letters or digits")
        return value

    pages: list[Annotated[str, Field(min_length=2, max_length=300)]] = Field(
        default_factory=list,
        max_length=5,
        description=(
            "Pages of this site to read first, such as /private-label. Take them from "
            "pages_not_read or other_pages_not_read of an earlier answer."
        ),
    )

    @model_validator(mode="after")
    def _on_the_site(self) -> ClaimsInput:
        root = self.domain.removeprefix("www.")
        for page in self.pages:
            inside = page.startswith("/") and not page.startswith("//")
            if re.search(r"\s", page) or not (inside or _same_site(_host_of(page), root)):
                raise ValueError("pages takes paths such as /about or addresses on the same site")
        self.pages = [re.sub(r"^http://", "https://", page) for page in self.pages]
        return self


class SignaturesInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None, min_length=2, max_length=80, description="Product or vendor name."
    )
    category: Category | None = Field(default=None, description="Software of one industry.")
    limit: int = Field(default=100, ge=1, le=400, description="The most products to return.")

    _named = field_validator("query")(_has_name)


# --- one page


@dataclass(frozen=True, slots=True)
class _Link:
    where: Literal[
        "link", "form", "frame", "script", "page_data", "link_redirect", "site_address", "asset"
    ]
    url: str
    text: str


@dataclass(frozen=True, slots=True)
class _Said:
    """Words of the page. ``text`` puts a number before its label and ``quote`` does not."""

    quote: str
    text: str
    where: str = "page text"
    # Why the words may not be the company's, such as a quotation or a price beside them.
    doubt: str | None = None
    # A row with a quantity column, so 4 may stand before the word mill.
    listed: bool = False
    # A table of the company's sites ticks this certificate.
    ticked: bool = False
    # The figures beside this one, which can say that the homes are managed.
    beside: str = ""


@dataclass(slots=True)
class _Page:
    url: str
    title: str
    site_name: str
    links: list[_Link]
    words: int
    text: str
    said: list[_Said]
    refresh: str | None
    data: list[dict[str, Any]]
    # Words of links that only a script can open.
    scripted: list[str] = field(default_factory=list)
    # The lines of the page in order, with each row of a table on one line.
    lines: list[str] = field(default_factory=list)
    # The newest day that the page gives for itself. Most pages give none.
    dated: str | None = None


_BREAK = "\x1e"
_BLOCKS = frozenset(
    "address article aside blockquote body br caption dd details div dl dt fieldset figcaption "
    "figure footer form h1 h2 h3 h4 h5 h6 header hr li main nav ol p section summary table tbody "
    "td tfoot th thead tr ul".split()
)
# A contact form that asks for 11-50 employees says nothing about the company.
_DROPPED = frozenset(
    "script style noscript template svg select option textarea button label blockquote title "
    "iframe object q".split()
)
# If one of these is never closed, the rest of the page stands inside it and is still shown.
_LEFT_OPEN = frozenset({"button", "label", "blockquote", "q", "object"})
_PAGE_PARTS = ["body", "main", "nav", "h1"]
_COUNTER = ("data-to-value", "data-target", "data-count", "data-to", "data-number", "data-end")
_COUNT = re.compile(r"[\d,.]*")
_CUSTOMER_VOICE = re.compile(r"(?i:testimonial)|(?:(?<![A-Za-z])review|Review)s?(?![a-z])")
# A quotation, and not a form that asks for a price quote.
_QUOTATION = re.compile(
    r"(?:(?:block|client|customer|pull)[-_]?)?quotes?(?:[-_](?:text|body|content|block|item|card))?",
    re.IGNORECASE,
)
# A mark such as 1 or * behind a number is a footnote. The 2 in m2 is not.
_FOOTNOTE = re.compile(r"[\s\d*\u2020\u2021\u00a7,()\[\]]+")
_SQUARE = re.compile(r"(?:^|[\d\s])(?:mm|cm|m|km|ft|in|yd)$")
# A no-break space inside a number stays, because 1 200 would read as two numbers.
_SPACE = re.compile(r"(?!(?<=\d)[\u00a0\u2009\u202f]\d{3}(?!\d))\s+")
_JOINED = re.compile(r"[\d+]$")
_LABEL_START = re.compile(r"[A-Za-z][a-z]{2}")
_NUMBER_BLOCK = re.compile(r"(?:over |about |nearly )?\d[\d,.]*\s?[km]?\s?\+?", re.IGNORECASE)


def _by_customer(tag: Tag) -> bool:
    if tag.name in ("html", "body", "main"):
        return False
    names = [str(n) for n in (*tag.get_attribute_list("class"), tag.get("id")) if n]
    # A blog post with the class tag-review is the company's.
    if any(_CUSTOMER_VOICE.search(n) and not n.startswith(("tag-", "category-")) for n in names):
        return True
    return any(_QUOTATION.fullmatch(name) for name in names) and not tag.find(["form", "input"])


def _hidden(tag: Tag) -> bool:
    """Whether the text of a tag is not shown or not the company's."""
    if tag.name in _DROPPED:
        return tag.name not in _LEFT_OPEN or not tag.find(_PAGE_PARTS)
    return _by_customer(tag)


def _row(tag: Tag) -> str:
    cells = (" ".join(_text_blocks(cell)) for cell in tag.find_all(["td", "th"], recursive=False))
    return " | ".join(cell for cell in cells if cell)


def _text_blocks(root: Tag, rows: bool = False) -> list[str]:
    """Visible text, one entry for each block, spaces joined and words unchanged.

    With ``rows`` a row of a table is one entry.
    """
    parts: list[str] = []
    stack: list[Any] = [root]
    while stack:
        item = stack.pop()
        if item is _BREAK:
            parts.append(_BREAK)
        elif isinstance(item, Tag):
            if _hidden(item):
                parts.append(" ")
                continue
            if rows and item.name == "tr" and not item.find("table"):
                parts += [_BREAK, _row(item), _BREAK]
                continue
            if item.name in ("sup", "sub") and _FOOTNOTE.fullmatch(item.get_text()):
                if not _SQUARE.search("".join(parts[-2:])):
                    parts.append(" ")
                    continue
            if item.name in _BLOCKS:
                parts.append(_BREAK)
                stack.append(_BREAK)
            elif parts and _JOINED.search(parts[-1]) and _LABEL_START.match(item.get_text()):
                parts.append(" ")  # <b>45</b><span>Trucks</span> looks like two lines
            if (count := _counter(item)) is not None:
                parts.append(count)
            else:
                stack.extend(reversed(item.contents))
        elif type(item) is NavigableString:
            parts.append(str(item))
    blocks = (_SPACE.sub(" ", part).strip() for part in "".join(parts).split(_BREAK))
    return [block for block in blocks if block]


def _counter(tag: Tag) -> str | None:
    """The end value of a counter that shows 0 until a script runs."""
    if tag.name == "br" or str(tag.get("data-start") or "0") not in ("0", "1"):
        return None  # text pasted from a chat window carries its own data-start and data-end
    for name in _COUNTER:
        value = str(tag.get(name) or "").strip()
        if value and re.fullmatch(r"\d[\d,]*", value) and len(tag.contents) < 2:
            if _COUNT.fullmatch(tag.get_text(strip=True)):
                return value
    return None


_LABELLED = re.compile(r"([^:\d]{3,40}): (\d[\d,.]*(?: ?(?:-|\u2013|\u2014|to) ?\d[\d,.]*)? ?\+?)")
_NUMBER_OF = re.compile(r"^(?:total )?(?:number|no\.) of ", re.IGNORECASE)
_NOUNS = "|".join(f"{t['nouns']}|{t.get('size', '(?!)')}" for t in _WORDS["numbers"].values())
_FACT_LABEL = re.compile(
    rf"(?:(?:our|total|number of|no\. of|year) )*(?:[\w-]+ ){{0,2}}(?:{_NOUNS}|founded|established)"
    r"(?: managed| under management| in)?:?",
    re.IGNORECASE,
)
_QUANTITY = re.compile(
    r"\b(?:qty|quantity|count|how many|no\.|number of \w+)(?!\w)|^#$", re.IGNORECASE
)
_MEASURE = re.compile(
    r"\b(?:tons?|tonnage|size|capacity|length|width|height|year|price|cost|rate|weight|feet|foot|ft"
    r"|inch(?:es)?|hp|max\w*|swing|travel|model|stroke|speed|rpm|axis|axes)\b",
    re.IGNORECASE,
)


def _number_first(label: str, number: str) -> str:
    return f"{number} {_NUMBER_OF.sub('', label.strip(' :'))}"


def _tables(soup: BeautifulSoup) -> Iterator[tuple[Tag, list[_Said]]]:
    """Tables whose heading says what the numbers are, with the rows that count something."""
    for table in soup.find_all("table")[:50]:
        rows = [
            [" ".join(_text_blocks(cell)) for cell in row.find_all(["td", "th"])]
            for row in table.find_all("tr")[:200]
        ]
        head = rows[0] if rows else []
        if len(head) < 2 or any(re.search(r"\d", cell) for cell in head):
            continue
        at = next((i for i, cell in enumerate(head) if i and _QUANTITY.search(cell)), None)
        if at is None and not any(_MEASURE.search(cell) for cell in head[1:]):
            continue
        said = [
            _Said(" ".join(row), _number_first(row[0], row[at]), listed=True)
            for row in rows[1:]
            if at is not None and len(row) > at and _NUMBER_BLOCK.fullmatch(row[at])
        ]
        yield table, said


_SITE_COLUMN = re.compile(
    r"(?:our |manufacturing |production )?(?:sites?|locations?|facilit(?:y|ies)|plants?"
    r"|address(?:es)?|factor(?:y|ies)|buildings?)",
    re.IGNORECASE,
)
_TICK = re.compile(r"[\u2713\u2714\u2705]\ufe0f?|yes|certified", re.IGNORECASE)
# Certifications by site. Certification roadmap and certifications we audit are other tables.
_CERTIFICATE_TITLE = re.compile(
    r"\W*(?:(?:our|current|company|registered|quality|facility|site|plant|locations?|standards?"
    r"|management|systems?|iso|and|by|of|the|at|each|all|list)\W+)*"
    r"(?:certifications?|certificates?|accreditations?|registrations?)"
    r"(?:\W+(?:(?:and|by|of|for|the|at|our|each|all|list|table|certifications?|accreditations?"
    r"|registrations?|approvals|compliance|sites?|locations?|facilit(?:y|ies)|plants?)\b\W*)+)?\W*",
    re.IGNORECASE,
)
# Below an ISO 9001 training or an ISO 9001 (planned) column a tick says something else.
_LABEL_END = re.compile(r"(?:[\W\d]|\b(?:certified|certification|certificate|[a-d]|rev))*", re.I)
_SOMEBODY_ELSE = re.compile(
    r"\b(?:networks?|partners?|suppliers?|vendors?|subcontractors?|compan(?:y|ies)|manufacturers?"
    r"|mills?|customers?|clients?)\b",
    re.IGNORECASE,
)


def _ticked(soup: BeautifulSoup) -> Iterator[_Said]:
    """Certificates that a table with a column of sites ticks, one line for each."""
    if any(_SOMEBODY_ELSE.search(tag.get_text(" ")) for tag in soup.find_all(["title", "h1"])[:3]):
        return
    for table in soup.find_all("table")[:50]:
        title = table.find("caption") or table.find_previous(re.compile(r"h[1-6]"))
        name = " ".join(title.get_text(" ").split())[:120] if title else ""
        if not _CERTIFICATE_TITLE.fullmatch(name):
            continue
        rows = [
            [" ".join(_text_blocks(cell)) for cell in row.find_all(["td", "th"])]
            for row in table.find_all("tr")[:200]
        ]
        head = rows[0] if rows else []
        site = next((i for i, cell in enumerate(head) if _SITE_COLUMN.fullmatch(cell)), None)
        if site is None or any(_SOMEBODY_ELSE.search(cell) for cell in head):
            continue
        for at, label in enumerate(head):
            standard = _ANY.match(label)
            if not standard or not _LABEL_END.fullmatch(label, standard.end()):
                continue
            of = next((r for r in rows[1:] if len(r) == len(head) and _TICK.fullmatch(r[at])), None)
            if of:
                line = f"{name}: {of[site][:200]} | {label} {of[at]}"
                yield _Said(line, line, "table", ticked=True)


def _tiles(soup: BeautifulSoup) -> Iterator[_Said]:
    """Figures such as 1,200 above the words Units Managed."""
    seen: set[int] = set()
    texts: dict[int, list[str]] = {}
    tables = list(_tables(soup))
    for _, said in tables:
        yield from said
    read = {id(table) for table, _ in tables}
    spots = [s.parent for s in soup.find_all(string=re.compile(r"^\W*\d[\d,.]*[kKmM]?\W*$"))]
    spots += [tag for name in _COUNTER for tag in soup.find_all(None, attrs={name: True})]
    for spot in spots[:400]:
        box: Tag | None = spot
        blocks: list[str] = []
        for _ in range(6):
            if box is None or box.name in ("body", "html", "[document]"):
                break
            blocks = texts.get(id(box)) or texts.setdefault(id(box), _text_blocks(box))
            if any(not _NUMBER_BLOCK.fullmatch(block) for block in blocks):
                break
            box = box.parent
        if box is None or id(box) in seen or not 2 <= len(blocks) <= 24:
            continue
        seen.add(id(box))
        if any(id(tag) in read or _by_customer(tag) for tag in (box, *box.parents)):
            continue
        counted = any(_counter(tag) for tag in box.find_all(True))
        where = "animated counter" if counted else "page text"
        kinds = "".join("N" if _NUMBER_BLOCK.fullmatch(block) else "L" for block in blocks)
        label_first = bool(re.fullmatch(r"(?:L+N)+", kinds))
        if re.fullmatch(r"LN(?:L+N)*L+", kinds):
            # Trucks, 45, Employees, 300 and a text reads both ways, so the labels decide.
            first, last = (bool(_FACT_LABEL.fullmatch(blocks[i])) for i in (0, -1))
            if first == last and (first or len(blocks[-1].split()) > 8):
                continue
            label_first = first
        elif not label_first and not re.fullmatch(r"L*(?:NL+)+", kinds):
            continue
        for i in (i for i, kind in enumerate(kinds) if kind == "N"):
            label = blocks[i - 1] if label_first else blocks[i + 1]
            quote = f"{label} {blocks[i]}" if label_first else f"{blocks[i]} {label}"
            yield _Said(quote, _number_first(label, blocks[i]) if label_first else quote, where)


_SENTENCE_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"'”’)]))\s+(?=[\"'“(]?[A-Z0-9])")
_ABBREVIATION = re.compile(
    r"(?:^|[\s(])(?:inc|co|corp|ltd|st|mr|mrs|ms|dr|no|est|approx|jr|sr|bros|vs|mt|sq|ft|u\.s)\.$",
    re.IGNORECASE,
)


def _sentences(block: str) -> list[str]:
    found: list[str] = []
    for piece in _SENTENCE_END.split(block):
        if found and _ABBREVIATION.search(found[-1]):
            found[-1] += f" {piece}"
        else:
            found.append(piece)
    return found


# 4x Haas mills and 4 - Haas mills in a list of machines.
_TIMES_SIGN = re.compile(
    rf"^(\d{{1,3}}) ?(?:[xX\u00d7]"
    rf"|[-\u2013](?=.*\b(?i:{_WORDS['numbers']['machines']['nouns']})\b)) "
    r"(?=[A-Z][\w-]* )",
)
_QUOTED = "The sentence is in quotation marks, so a customer may be speaking."
_PRICED = "It stands beside a price, so it may describe a plan and not the company."
_PRICE = re.compile(
    r"[$\u20ac\u00a3] ?\d[\d,.]* ?(?:/|per |a )|/ ?mo(?:nth)?\b|\bper (?:month|user|seat)\b"
    r"|\bfree trial\b",
    re.IGNORECASE,
)
_OPEN = re.compile(r"[\"\u201c](?=\w)[^\"\u201d]*$")


def _speech(blocks: list[str]) -> Iterator[_Said]:
    """The sentences of the page, with a doubt on those in quotation marks or beside a price."""
    for at, block in enumerate(blocks):
        near = blocks[max(0, at - 2) : at + 3]
        priced = len(block.split()) <= 6 and any(_PRICE.search(b) for b in near if len(b) < 60)
        if pair := _LABELLED.fullmatch(block):
            yield _Said(block, _number_first(pair[1], pair[2]))
            continue
        before = ""
        for sentence in _sentences(block):
            quoted = _OPEN.search(before) or re.match(r"[\"\u201c]\w", sentence)
            doubt = _QUOTED if quoted else _PRICED if priced else None
            plain = _TIMES_SIGN.sub(r"\1 ", re.sub(r" ?[\u00ae\u2122]", "", sentence))
            yield _Said(sentence, plain, doubt=doubt)
            before += sentence + " "


def _structured(soup: BeautifulSoup) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for tag in soup.find_all("script", type="application/ld+json")[:20]:
        try:
            data = json.loads(tag.get_text())
        except (ValueError, RecursionError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in [i for i in items if isinstance(i, dict)]:
            graph = item.get("@graph")
            found += [i for i in graph if isinstance(i, dict)] if isinstance(graph, list) else []
            found.append(item)
    return found


def _page_date(soup: BeautifulSoup, data: list[dict[str, Any]]) -> str | None:
    """When the publisher last changed the page, as its own data says."""
    names = re.compile(r"^(?:article:(?:modified|published)_time|og:updated_time)$")
    told = [tag.get("content") for tag in soup.find_all("meta", property=names)]
    pages = [i for i in data if re.search(r"Page|Article|Posting", str(i.get("@type")))]
    told += [item.get(key) for item in pages for key in ("dateModified", "datePublished")]
    days = [d[0] for d in (re.match(r"(?:19|20)\d\d-\d\d-\d\d", str(t)) for t in told) if d]
    return max((d for d in days if d <= datetime.now(UTC).date().isoformat()), default=None)


# Where plugins that load late keep the address of a frame or a script.
_SOURCES = ("src", "data-src", "data-lazy-src", "data-rocket-src", "data-litespeed-src")
# Menus use javascript:void(0) and lead nowhere.
_SCRIPT_LINK = re.compile(r"\s*javascript:(?!\s*(?:void\b|;|//|$))", re.IGNORECASE)
# A button with onclick="location.href='/portal'" is a link.
_GOES_TO = re.compile(r"(?:location(?:\.href)?\s*=|\bopen\(|location\.assign\()\s*['\"]([^'\"]+)")
_ASKS = re.compile(
    r"(?:(?:client|customer|guest|homeowner|member|owner|patient|renter|resident|student"
    r"|tenant)s? )?"
    r"(?:log ?in|sign ?in|portal)(?: (?:or|to|here|now)\b.*)?|(?:book|pay|reserve|schedule)"
    r"(?: \w+)?(?: now| online| rent| bill| here)",
    re.IGNORECASE,
)


def _opens_by_script(tag: Tag, label: str) -> bool:
    """Whether a login or booking button names no address, so that nobody can say where it leads."""
    if not _ASKS.fullmatch(label):
        return False
    if _GOES_TO.search(str(tag.get("onclick") or "")):
        return False
    form = tag.find_parent("form")
    if form:
        fields = [f for f in form.find_all(["input", "select", "textarea"]) if f is not tag]
        kinds = {str(f.get("type") or "text").lower() for f in fields}
        target = str(form.get("action") or "")
        return kinds <= {"hidden", "submit"} and not re.match(r"(?:https?:)?//", target)
    menu = tag.get("aria-haspopup") or tag.get("data-toggle") or tag.get("data-bs-toggle")
    item = tag.find_parent("li") or tag
    return str(menu or "modal") in ("modal", "dialog") and len(item.find_all("a", href=True)) < 2


# Data that a page carries for its own menus, such as the portal address of each office.
_PAGE_DATA = re.compile(
    r"__next_f\b|__(?:NEXT|NUXT|APOLLO|INITIAL|PRELOADED|REDUX)\w*__|__remixContext\b"
)
_DATA_ADDRESS = re.compile(r"[\"'](https?://[^\"'\\\s<>]{4,300})(?=\\*[\"'])")


# The usual line that adds a script to a page, such as s.src = 'https://chat.example/chat.js'.
_ADDED_SCRIPT = re.compile(
    r"\.src\s*=\s*(?:\w+\s*=\s*)?[\"'`]((?:https?:)?//[^\"'`\\\s<>]{4,300})[\"'`]"
)


def _data_links(tag: Tag) -> Iterator[_Link]:
    """Known customer addresses in the data of a page. Other program code is not searched."""
    text = tag.get_text()
    for address in dict.fromkeys(_ADDED_SCRIPT.findall(text.replace("\\/", "/"))):
        link = _Link("script", address if address[0] == "h" else f"https:{address}", "")
        try:
            if _match(link):
                yield link
        except ValueError:
            continue
    if "json" not in str(tag.get("type") or "").lower() and not _PAGE_DATA.search(text[:5000]):
        return
    text = re.sub(r"\\+(?:/|u002[fF])", "/", text)
    for address in dict.fromkeys(_DATA_ADDRESS.findall(text)):
        try:
            link = _Link("page_data", address, "")
            if _match(link):
                yield link
        except ValueError:
            continue


_LINKED = ["a", "area", "form", "button", "input", "iframe", "frame", "script", "link", "img"]
_SCRIPT_MOVE = re.compile(
    r"location(?:\.href)?\s*=\s*[\"']([^\"'\s]+)[\"']"
    r"|location\.(?:replace|assign)\(\s*[\"']([^\"'\s]+)[\"']"
)


def _script_move(soup: BeautifulSoup) -> str | None:
    """Where a page without text sends every visitor by a short script."""
    code = " ".join(tag.get_text() for tag in soup.find_all("script", src=False))
    found = _SCRIPT_MOVE.search(code)
    if not found or len(code) > 1500 or re.search(r"\bif\b|\?[^\"'=]*:|cookie", code):
        return None
    return found[1] or found[2]


def _parse(result: HttpResult, sentences: bool) -> _Page:
    charset = re.search(r"charset=[\"']?([\w-]+)", result.header("content-type") or "")
    soup = BeautifulSoup(result.content, "html.parser", from_encoding=charset and charset[1])
    base = soup.find("base", href=True)
    start = urljoin(result.url, str(base["href"])) if isinstance(base, Tag) else result.url
    links: list[_Link] = []
    scripted: list[str] = []

    def add(
        where: Literal["link", "form", "frame", "script", "asset"], address: object, text: str
    ) -> None:
        try:
            url = urljoin(start, str(address or "").strip())
            if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
                return
            found = _Link(where, url, text[:80])
            if where != "asset" or _match(found):  # a picture or a style sheet is no link
                links.append(found)
        except ValueError:
            return

    for tag in soup.find_all(_LINKED):
        if tag.name in ("a", "area") and tag.get("href"):
            label = " ".join(tag.get_text(" ").split()) or str(tag.get("aria-label") or "")
            images = tag.find_all("img", alt=True) if not label else []
            label = label or " ".join(" ".join(str(i["alt"]) for i in images).split())
            address = str(tag["href"]).strip()
            nowhere = address.startswith(("#", "javascript:")) and not (
                address[1:] and soup.find(id=address[1:])
            )
            if _SCRIPT_LINK.match(address) or (nowhere and _opens_by_script(tag, label)):
                scripted.append(label)
            add("link", tag["href"], label)
        elif tag.name == "form" and tag.get("action"):
            add("form", tag["action"], "")
        elif tag.name in ("button", "input") and tag.get("formaction"):
            add("form", tag["formaction"], " ".join(tag.get_text(" ").split()))
        elif tag.name in ("button", "input"):
            label = " ".join(tag.get_text(" ").split()) or str(tag.get("value") or "")
            if _opens_by_script(tag, label):
                scripted.append(label)
        elif tag.name in ("iframe", "frame", "script"):
            if tag.name == "script" and not tag.get("src"):
                links += _data_links(tag)
            for name in (name for name in _SOURCES if tag.get(name)):
                where: Literal["frame", "script"] = "script" if tag.name == "script" else "frame"
                add(where, tag[name], str(tag.get("title") or "") if where == "frame" else "")
        elif tag.name in ("link", "img"):
            add("asset", tag.get("href") or tag.get("src") or tag.get("data-src"), "")
    for tag in soup.find_all(onclick=True):
        if opens := _GOES_TO.search(str(tag["onclick"])):
            add("link", opens[1], " ".join(tag.get_text(" ").split()))
    refresh = soup.find("meta", attrs={"http-equiv": re.compile("^refresh$", re.IGNORECASE)})
    target = re.match(
        r"\s*[\d.]+\s*[;,]\s*(?:url\s*=)?\s*[\"']?([^\"'\s]+)",
        str(refresh.get("content") or "") if isinstance(refresh, Tag) else "",
        re.IGNORECASE,
    )
    move = target[1] if target else None
    named = soup.find("meta", property="og:site_name")
    blocks = _text_blocks(soup)
    if not move and sum(len(block.split()) for block in blocks) < 60:
        move = _script_move(soup)
    said: list[_Said] = []
    if sentences:
        said += _speech(blocks)
        tiles = list(_tiles(soup))
        for at, tile in enumerate(tiles):
            near = " | ".join(t.quote for t in tiles[max(0, at - 2) : at + 3])
            said.append(replace(tile, beside=near))
        alts = (" ".join(str(i["alt"]).split()) for i in soup.find_all("img", alt=True))
        said += _ticked(soup)
        said += _description(soup)
        said += [_Said(alt, alt, "image label") for alt in dict.fromkeys(alts) if alt]
    data = _structured(soup) if sentences else []
    return _Page(
        url=result.url,
        title=" ".join(soup.title.get_text().split())[:200] if soup.title else "",
        site_name=str(named.get("content") or "").strip()[:80] if isinstance(named, Tag) else "",
        links=links,
        words=sum(len(block.split()) for block in blocks),
        text=" ".join(blocks)[:2000],
        said=said,
        refresh=_joined(start, move),
        data=data,
        scripted=scripted,
        lines=_text_blocks(soup, rows=True) if sentences else [],
        dated=_page_date(soup, data) if sentences else None,
    )


def _joined(start: str, address: str | None) -> str | None:
    try:
        return urljoin(start, address) if address else None
    except ValueError:
        return None


def _description(soup: BeautifulSoup) -> Iterator[_Said]:
    """What the company wrote about the page for search engines. A page of scripts has it too."""
    tags = soup.find_all("meta", attrs={"name": re.compile("^description$", re.IGNORECASE)})
    tags += soup.find_all("meta", property="og:description")
    texts = (" ".join(str(tag.get("content") or "").split()) for tag in tags[:4])
    for text in dict.fromkeys(text for text in texts if text):
        yield from (_Said(line, line, "page description") for line in _sentences(text))


def _trouble(page: _Page, result: HttpResult, root: str) -> str | None:
    """Why a page that arrived is not a readable page of the company."""
    urls = [link.url for link in page.links] + [page.refresh or ""]
    if result.header("cf-mitigated"):
        return "bot_check"
    if page.words < 120 and _BOT_CHECK.search(page.title):
        return "bot_check"
    if page.words < 60 and any(_BOT_CHECK_URL.search(url) for url in urls):
        return "bot_check"
    if re.search(rf"\b{re.escape(root)}(?: domain)? (?:is|may be) for sale\b", page.title, re.I):
        return "parked"  # a seller's page can be long
    text = f"{page.title} {page.text}" if page.words < 150 else ""
    inside = {u for u in urls if _same_site(_host_of(u), root) and not _FILE.search(u)}
    if len(inside) < 3 and _BLOCKED.search(text):
        return "refused"
    # A page that links to a known portal belongs to a working company.
    if not any(_match(link) for link in page.links):
        if text and (_PARKED.search(text) or any(_PARKING_HOSTS.search(_host_of(u)) for u in urls)):
            return "parked"
        if page.words < 60 and any(urlsplit(url).path == "/lander" for url in urls):
            return "parked"
        if page.words < 60 and _PARKED_CODE.search(result.content):
            return "parked"
        if page.words < 60 and _SERVER_PAGE.search(text):
            return "placeholder"
        if page.words < 60 and _SOON.search(text) and not _SHOWS_WORK.search(text):
            # New listings coming soon is also a line of a working site with a login.
            if not any(_OFFERED.search(_link_words(link)) for link in page.links):
                return "placeholder"
    if page.words < 40 and len(inside) < 4:
        scripts = b"<script" in result.content.lower()
        return "script_only" if scripts else "empty_page" if page.words < 15 else None
    return None


_OFFERED = re.compile(rf"\b(?:{'|'.join(_WORDS['software_pages'].values())})\b")
_SHOWS_WORK = re.compile(rf"\d\+? (?:[\w-]+ ){{0,3}}(?:{_NOUNS})\b", re.IGNORECASE)


def _plain_words(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", unquote(text).lower()).strip()


def _path_words(path: str) -> tuple[str, str]:
    """The words of the folders and of the page in an address."""
    folder, _, last = path.rstrip("/").rpartition("/")
    return _plain_words(folder), _plain_words(re.sub(r"\.(?:aspx?|html?|php)$", "", last))


def _link_words(link: _Link) -> str:
    parts = urlsplit(link.url)
    host = parts.hostname or ""
    return re.sub(r"[^a-z0-9]+", " ", f"{link.text} {host} {parts.path}".lower())


def _same_site(host: str, root: str) -> bool:
    return host == root or host.endswith(f".{root}")


# Words that say what a company does. Two plumbers share them and are not one company.
_TRADE_WORDS = re.compile(
    r"plumb(?:ing|ers?)|heating|cooling|hvac|andair|air|mechanical|electric(?:al)?|roofing|septic"
    r"|pumping|moving|movers|storage|vanlines|property|properties|management|realty|realestate"
    r"|rentals?|vacation|homes?|apartments|hotels?|motel|resorts?|suites|hospitality|flooring"
    r"|floors|carpets?|tiles?|truck|trailer|diesel|repair|services?|tennis|fitness|aviation"
    r"|flight|academy|school|pools?|foods?|machin(?:e|ing)|manufacturing|solutions|systems"
    r"|security|group|company|the|and|club|center"
)


def _same_name(one: str, other: str) -> bool:
    """Whether two domains carry one company name, as acmemoving.net and acme-moving.com do."""
    names = []
    for host in (one, other):
        labels = host.split(".")[:-1]
        if len(labels) > 1 and labels[-1] in ("co", "com", "net", "org"):
            labels.pop()
        names.append(re.sub(r"[^a-z0-9]", "", labels[-1] if labels else ""))
    match = SequenceMatcher(None, names[0], names[1], autojunk=False).find_longest_match()
    if match.size < 5 or match.size < 0.6 * min(map(len, names)):
        return False
    # smithplumbing and jonesplumbing share only their trade.
    own = sorted((_TRADE_WORDS.sub("", name) for name in names), key=len)
    shared = _TRADE_WORDS.sub("", names[0][match.a : match.a + match.size])
    return len(shared) >= 4 or (len(own[0]) >= 3 and own[0] in own[1]) or names[0] == names[1]


# --- one visit


class _Unread(Exception):
    def __init__(self, reason: str, address: str = "", status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.address = address
        self.status = status


@dataclass(slots=True)
class _Visit:
    domain: str
    status: str = "read"
    reason: str | None = None
    moved_to: str | None = None
    http_status: int | None = None
    pages: list[_Page] = field(default_factory=list)
    unread: list[dict[str, JsonValue]] = field(default_factory=list)
    relevant_unread: int = 0
    # Linked pages of the site whose name fits no question. They were not read.
    others: list[str] = field(default_factory=list)
    # Addresses of other sites that a page of this site leads to.
    redirects: list[_Page] = field(default_factory=list)
    read_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    @property
    def address(self) -> str:
        return f"https://{self.domain}/"

    def skip(self, url: str, reason: str, relevant: bool = True) -> None:
        self.unread.append({"url": url[:300], "reason": reason})
        self.relevant_unread += relevant and reason not in _SETTLED

    def leads(self, url: str, target: str) -> None:
        link = _Link("link_redirect", target, "")
        self.redirects.append(_Page(url, "", "", [link], 0, "", [], None, []))


class _Reader:
    """Reads the pages of one site, one at a time, inside the page and time limits."""

    def __init__(
        self,
        http: HttpGateway,
        domain: str,
        sentences: bool,
        shut: dict[str, tuple[float, str]],
    ) -> None:
        self._http = http
        self._shut = shut
        self._sentences = sentences
        self._until = time.monotonic() + _SECONDS
        self._last = 0.0
        self.root = domain.removeprefix("www.")
        self.visit = _Visit(domain)

    async def _fetch(self, url: str) -> HttpResult:
        """One request, never repeated. The shared client would retry a refusal."""
        if url in self._shut:
            raise _Unread(self._shut[url][1])
        wait = _GAP - (time.monotonic() - self._last) if self._last else 0.0
        left = self._until - time.monotonic() - max(0.0, wait)
        if left < 1:
            raise _Unread("time_limit")
        await asyncio.sleep(max(0.0, wait))
        host = urlsplit(url).hostname or ""
        try:
            async with asyncio.timeout(min(left, _PAGE_SECONDS)):
                result = await self._http._request_once(
                    "GET",
                    url,
                    params=None,
                    # A kept connection may be dead by the next page, and no page is asked twice.
                    headers={
                        "User-Agent": _CLIENT,
                        "Accept": "text/html",
                        "Connection": "close",
                    },
                    json_body=None,
                    form_body=None,
                    allowed_hosts=(host,),
                    timeout_seconds=min(left, _PAGE_SECONDS),
                    max_bytes=_MAX_BYTES,
                )
        except UnsafeUpstreamURL as exc:
            if not self.visit.pages:
                raise
            raise _Unread("private_address") from exc
        except UpstreamResponseTooLarge as exc:
            raise _Unread("too_large") from exc
        except UpstreamRateLimited as exc:
            raise _Unread("wait", status=503) from exc
        except UpstreamError as exc:
            raise _Unread("dns") from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise _Unread("timeout") from exc
        except httpx.ProxyError as exc:
            # A proxy answers 502 or 504 for a name without a server. Other codes are its own.
            dead = re.match(r"\s*50[24]\b", str(exc))
            raise _Unread("connection_failed" if dead else "network_blocked") from exc
        except httpx.HTTPError as exc:
            secure = re.search(r"ssl|tls|certificate", str(exc), re.IGNORECASE)
            raise _Unread("tls" if secure else "connection_failed") from exc
        except ValueError as exc:  # a port or a length that is no number
            raise _Unread("connection_failed") from exc
        finally:
            self._last = time.monotonic()
        status = result.status_code
        if status in _REFUSALS or result.header("cf-mitigated"):
            raise self._refusal(url, "refused", status)
        if status == 503 and named_wait(result.header("retry-after")):
            raise _Unread("wait", status=status)
        return result

    def _refusal(self, url: str, reason: str, status: int) -> _Unread:
        self._shut[url] = (time.monotonic(), reason)
        return _Unread(reason, status=status)

    def _next(self, url: str, result: HttpResult, seen: set[str]) -> str | None:
        """Where a redirect leads, if it stays on the site."""
        location = result.header("location")
        if result.status_code not in (301, 302, 303, 307, 308) or not location:
            return None
        try:
            target = urljoin(url, location)
        except ValueError as exc:
            raise _Unread("connection_failed") from exc
        if not _same_site(_host_of(target), self.root):
            raise _Unread("moved", target)
        plain = target.startswith("http://")
        target = re.sub(r"^http://([^/:]+)(?::80)?", r"https://\1", target).split("#")[0]
        if target in seen or len(seen) > _HOPS:
            raise _Unread("http_only" if plain else "redirect_loop")
        seen.add(target)
        return target

    async def open(self, url: str) -> _Page:
        seen = {url}
        while True:
            result = await self._fetch(url)
            if target := self._next(url, result, seen):
                url = target
                continue
            status = result.status_code
            if status in (404, 410):
                raise _Unread("not_found", status=status)
            if not 200 <= status < 300:
                raise _Unread("server_error", status=status)
            kind = (result.header("content-type") or "text/html").split(";")[0].strip().lower()
            markup = not result.content.strip() or b"<" in result.content
            if kind not in ("text/html", "application/xhtml+xml") or not markup:
                raise _Unread("not_html")
            page = await asyncio.to_thread(_parse, result, self._sentences)
            trouble = await asyncio.to_thread(_trouble, page, result, self.root)
            if trouble in ("bot_check", "refused"):
                raise self._refusal(url, trouble, status)
            if page.words < 60 and page.refresh not in (None, url) and trouble != "parked":
                moved = HttpResult(url, 302, {"location": str(page.refresh)}, b"", "utf-8")
                if target := self._next(url, moved, seen):
                    url = target
                    continue
            if trouble in ("parked", "placeholder"):
                raise _Unread(trouble, status=status)
            blank = trouble == "empty_page" and not page.links
            if not blank and page.url not in [known.url for known in self.visit.pages]:
                self.visit.pages.append(page)
            if trouble:
                raise _Unread(trouble, status=status)
            return page

    async def _first(self) -> _Page:
        """The home page, tried on the other of example.com and www.example.com if one fails."""
        given = self.visit.domain
        other = self.root if given.startswith("www.") else f"www.{given}"
        try:
            return await self.open(self.visit.address)
        except _Unread as exc:
            if exc.reason not in _OTHER_NAME_MAY_WORK:
                raise
            try:
                return await self.open(f"https://{other}/")
            except _Unread as again:
                same = {*_OTHER_NAME_MAY_WORK, "network_blocked", "time_limit"}
                raise (exc if again.reason in same else again) from exc

    async def _new_address(self, target: str) -> _Page | None:
        """The home page of a company that took another domain with the same name in it."""
        host = _host_of(target)
        if (
            not _same_name(host, self.root)
            or _PARKING_HOSTS.search(host)
            or _SHARED_SITES.search(host)
            or _match(_Link("link_redirect", target, ""))
        ):
            return None
        before, self.root = self.root, host.removeprefix("www.")
        secure = re.sub(r"^http://([^/:]+)(?::80)?", r"https://\1", target).split("#")[0]
        try:
            page = await self.open(secure)
        except _Unread as exc:
            self.root = before
            self.visit.pages.clear()
            if exc.reason in _NOT_NOW:
                self.visit.skip(secure, exc.reason)
            return None
        self.visit.moved_to = page.url.split("?")[0][:300]
        return page

    async def home(self) -> _Page | None:
        try:
            try:
                return await self._first()
            except _Unread as exc:
                # A new owner of the domain would speak of another company.
                found = await self._new_address(exc.address) if exc.reason == "moved" else None
                if found is None:
                    raise
                return found
        except _Unread as exc:
            visit = self.visit
            visit.reason, visit.http_status = exc.reason, exc.status
            if exc.reason == "moved":
                parked = _PARKING_HOSTS.search(_host_of(exc.address))
                visit.status = "parked" if parked else "moved"
                visit.reason = "parked" if parked else "moved"
                parts = urlsplit(exc.address)
                visit.moved_to = f"{parts.scheme}://{parts.netloc}{parts.path}"[:300]
                if not parked:
                    visit.leads(visit.address, exc.address)
            else:
                visit.status = {
                    "refused": "refused",
                    "bot_check": "refused",
                    "parked": "parked",
                    "placeholder": "parked",
                    "script_only": "script_only",
                }.get(exc.reason, "partly_read" if visit.pages else "unreachable")
            visit.skip(visit.address, exc.reason)
            return None

    def _offered(self, home: _Page, groups: dict[str, tuple[int, str]]) -> list[str]:
        """Pages of this site that a page offers, best first, one of each kind first."""
        host = _host_of(home.url)
        hosts = {host, host.removeprefix("www."), f"www.{host.removeprefix('www.')}"}
        found: dict[str, tuple[int, bool, str]] = {}
        for link in home.links:
            parts = urlsplit(link.url)
            named = parts.hostname or ""
            # portal.example.com is worth a visit for software, and its name says what it is.
            inner = named not in hosts and _same_site(named, self.root)
            if inner and self._sentences:  # trust.example.com and careers.example.com
                inner = not _PROGRAM.search(_plain_words(named.removesuffix(self.root)))
            if link.where != "link" or not (inner or named in hosts):
                continue
            if parts.path in ("", "/") and not inner:
                continue
            at = f"{named if inner else host}{parts.path or '/'}"
            url = f"https://{at}" + (f"?{parts.query}" if parts.query else "")
            folder, last = _path_words(parts.path)
            if inner:
                last = last or _plain_words(named.removesuffix(self.root))
            text = _plain_words(link.text)
            if url.rstrip("/") == home.url.rstrip("/") or _AVOID.search(
                f"{folder} {last} | {text}"
            ):
                continue
            # The search of a rental company is the list of its homes.
            homes = (
                "home_list" in groups and last in ("search", "search results") and not parts.query
            )
            if self._sentences and not homes and _NO_FACTS.search(f"{last} | {text}"):
                continue
            # A long line is the heading of an article and no name of a page.
            names = [n for n, most in ((last, 6), (text, 8)) if len(n.split()) <= most]
            for group, (score, pattern) in groups.items():
                exact = any(re.fullmatch(pattern, name) for name in names)
                if not any(re.search(rf"\b(?:{pattern})\b", name) for name in names):
                    if (
                        not names
                        or _FILE.search(url)
                        or not re.search(rf"\b(?:{pattern})\b", folder)
                    ):
                        continue
                    score = 1
                if (score, exact) > found.get(url, (0, False))[:2]:
                    # A login page and a page for tenants are of one kind.
                    found[url] = (score, exact, "portal" if group == "login" else group)
        kept: dict[str, tuple[int, bool, str]] = {}
        for url, value in found.items():
            stem = url.split("?")[0].rstrip("/")
            # Below /rentals only a page such as /rentals/apply is a page of its own.
            last = _path_words(urlsplit(stem).path)[1]
            above = any(stem.startswith(other.split("?")[0].rstrip("/") + "/") for other in found)
            above = above and not re.search(rf"\b(?:{groups[value[2]][1]})\b", last)
            if not above and stem not in {u.split("?")[0].rstrip("/") for u in kept}:
                kept[url] = value
        # /quality says more about the company than /services/molding/quality.
        ranked = sorted(kept.items(), key=lambda i: (*i[1][:2], -i[0].count("/")), reverse=True)
        # Pages that only often hold the fact wait until the pages named after it are read.
        first = {group: url for url, (_, _, group) in reversed(ranked) if group[-5:] != "_more"}
        order = [url for url, _ in ranked if url in first.values()]
        return order + [url for url, _ in ranked if url not in order]

    def _linked_pages(self, page: _Page, known: set[str]) -> list[str]:
        """Other pages of this site, those that often speak of the company first."""
        host = _host_of(page.url)
        found: dict[str, tuple[bool, int]] = {}
        for link in page.links:
            parts = urlsplit(link.url)
            if link.where != "link" or (parts.hostname or "").removeprefix("www.") != self.root:
                continue
            words = f"{' '.join(_path_words(parts.path))} | {_plain_words(link.text)}"
            url = f"https://{host}{parts.path}"
            if parts.query and re.search(r"\.(?:php|aspx?|cfm)$", parts.path, re.IGNORECASE):
                url += f"?{parts.query}"
            if (
                parts.path in ("", "/")
                or _FILE.search(parts.path)
                or _AVOID.search(words)
                or _NO_FACTS.search(words)
                or url.rstrip("/") in known
            ):
                continue
            known.add(url.rstrip("/"))
            found[url] = not _GENERAL_PAGES.search(words), parts.path.rstrip("/").count("/")
        return sorted(found, key=lambda url: found[url])

    def _name_trust_centers(self, page: _Page) -> None:
        """Certificates such as SOC 2 often stand at an address of another company."""
        for link in page.links:
            host = _host_of(link.url)
            if link.where != "link" or _same_site(host, self.root) or _SHARED_SITES.search(host):
                continue
            if not (_TRUST_VENDORS.search(host) or _TRUST_CENTER.search(_plain_words(link.text))):
                continue
            url = link.url.split("?")[0].split("#")[0]
            if url[:300] not in [row["url"] for row in self.visit.unread]:
                self.visit.skip(url, "trust_center")

    async def _read_more(self, left: int, known: set[str]) -> None:
        """Spend the pages that are left on other pages of the site, and name the unread ones."""
        visit = self.visit
        queue = [url for page in visit.pages for url in self._linked_pages(page, known)]
        stopped = any(row["reason"] in _STOPS for row in visit.unread)
        while queue and not stopped and left > 0:
            url = queue.pop(0)
            left -= 1
            try:
                queue += self._linked_pages(await self.open(url), known)
            except _Unread as exc:
                visit.skip(url, "leaves_site" if exc.reason == "moved" else exc.reason)
                stopped = exc.reason in _STOPS
        visit.others = queue

    async def read(
        self,
        groups: dict[str, tuple[int, str]],
        max_pages: int,
        first: Iterable[str] = (),
        trust: bool = False,
    ) -> _Visit:
        home = await self.home()
        visit = self.visit
        if home is None:
            return visit
        if "home_list" in groups and not _lets_by_night(home):
            groups = {name: group for name, group in groups.items() if name != "home_list"}
        offered = "|".join(pattern for _, pattern in groups.values())
        if any(re.search(rf"\b(?:{offered})\b", _plain_words(text)) for text in home.scripted):
            visit.skip(home.url, "script_link")
        read = 1
        stopped = ""
        wanted = [urljoin(home.url, page) for page in first]
        wanted = [url for url in wanted if url.rstrip("/") != home.url.rstrip("/")]
        queue = [*wanted, *(url for url in self._offered(home, groups) if url not in wanted)]
        inner = {k: v for k, v in groups.items() if k in ("login", "portal", "payment", "booking")}
        linked = {link.url.split("#")[0].rstrip("/") for link in home.links} | set(queue)
        at = 0
        while at < len(queue):
            url = queue[at]
            at += 1
            if _FILE.search(urlsplit(url).path):
                visit.skip(url, "document", relevant=self._sentences)  # a PDF links no portal
                continue
            if stopped or read >= max_pages:
                visit.skip(url, stopped or "page_limit")
                continue
            try:
                page = await self.open(url)
                read += 1
                if not self._sentences and not any(_match(link) for link in page.links):
                    # A page for residents often holds the login one step further.
                    more = [u for u in self._offered(page, inner) if u.rstrip("/") not in linked]
                    queue[at:at] = more[:2]
                    linked.update(u.rstrip("/") for u in more)
                elif self._sentences:
                    # A page about quality leads to the page with the certificates.
                    more = [u for u in self._offered(page, groups) if u.rstrip("/") not in linked]
                    queue += more
                    linked.update(u.rstrip("/") for u in more)
            except _Unread as exc:
                if exc.reason == "moved":
                    visit.leads(url, exc.address)
                    at_vendor = trust and _TRUST_CENTER.search(_plain_words(_host_of(url)))
                    visit.skip(url, "trust_center" if at_vendor else "leaves_site")
                    continue
                visit.skip(url, exc.reason)
                refused = exc.reason in ("refused", "bot_check")
                if refused and not exc.status:
                    continue  # refused on an earlier call and not asked again
                read += exc.reason not in ("time_limit", "wait")
                if refused:
                    stopped = "after_refusal"
                elif exc.reason in ("time_limit", "wait"):
                    stopped = exc.reason
        if self._sentences:
            known = {*queue, *(page.url for page in visit.pages)}
            await self._read_more(max_pages - read, {url.rstrip("/") for url in known})
        for page in visit.pages if trust else ():
            self._name_trust_centers(page)
        return visit


# --- software


def _template(text: str) -> str:
    """{account}.example.com as a pattern. Two stars stand for any names."""
    text = re.escape(text).replace(r"\*\*", ".+")
    text = text.replace(r"\{account\}", r"(?P<account>[^/.?&]+)")
    return re.sub(r"\\\{\w+\\\}", r"(?P<server>[^/.?&]+)", text)


@dataclass(frozen=True, slots=True)
class _Rule:
    product: dict[str, Any]
    host: re.Pattern[str]
    path: re.Pattern[str] | None
    not_path: re.Pattern[str] | None
    only: frozenset[str]
    skip: frozenset[str]
    query: str | None
    text: str | None  # words that the link must show, such as powered by


def _paths(values: Iterable[str]) -> re.Pattern[str]:
    # A single slash is the bare address and no page below it.
    each = "|".join("/?$" if v == "/" else rf"{_template(v.rstrip('/'))}(?![\w-])" for v in values)
    each = each.replace("(?P<server>", "(?:")
    # Every alternative would name the same group, so each keeps its own copy.
    names = iter(range(99))
    each = re.sub(r"\(\?P<account>", lambda _: f"(?P<account{next(names)}>", each)
    return re.compile(rf"(?:{each})", re.IGNORECASE)


_RULES = tuple(
    _Rule(
        # A rule can prove less than the product's main sign and then says so itself.
        product=product | {k: rule[k] for k in ("confidence", "caution") if k in rule},
        host=re.compile(_template(rule["host"])),
        path=_paths(rule["paths"]) if "paths" in rule else None,
        not_path=_paths(rule["not_paths"]) if "not_paths" in rule else None,
        only=frozenset(rule.get("only", ("link", "form", "frame", "script"))),
        skip=frozenset((*_SIGNS["not_accounts"], *rule.get("skip", ()))),
        query=rule.get("account_in"),
        text=rule.get("text"),
    )
    for product in _PRODUCTS
    for rule in product["rules"]
)
_SHARED_ACCOUNTS = frozenset(_SIGNS["shared_accounts"])


def _match(link: _Link) -> tuple[dict[str, Any], str | None, str] | None:
    """The product behind an address, the account in it and the address without private parts."""
    aside = ("link_redirect", "page_data", "site_address")
    where = "link" if link.where in aside else link.where
    parts = urlsplit(link.url)
    host = (parts.hostname or "").rstrip(".")
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    for rule in _RULES:
        if where not in rule.only or (rule.text and rule.text not in link.text.lower()):
            continue
        named = rule.host.fullmatch(host)
        if not named and "account" in rule.host.groupindex:
            # Some companies link to www.acme.example.com. The account is acme.
            named = rule.host.fullmatch(host.removeprefix("www."))
        if not named:
            continue
        own = host.removeprefix("www.") in rule.product.get("vendor_sites", ())
        if own and rule.host.pattern != re.escape(host):
            continue  # mychart.org is a page of the vendor and mychart.example.org is not
        found = {k: v for k, v in named.groupdict().items() if v}
        if rule.skip & set(found.values()) or (rule.not_path and rule.not_path.match(path)):
            continue
        if rule.path:
            if not (at := rule.path.match(path)):
                continue
            if named_in_path := [v for v in at.groupdict().values() if v]:
                found["account"] = named_in_path[0]
        account = found.get("account")
        shown = f"{parts.scheme}://{host}{path if parts.path else ''}"
        if rule.query and (values := parse_qs(parts.query).get(rule.query)):
            account = values[0][:80]
            shown += f"?{rule.query}={quote(account, safe='')}"
        if account and (account in _SHARED_ACCOUNTS or account in rule.skip):
            account = None
        return rule.product, account, shown[:300]
    return None


def _same_words(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def _names(product: dict[str, Any]) -> list[str]:
    return [product["product"], product["vendor"], *product.get("other_names", ())]


def _vendor_sites() -> dict[str, dict[str, Any]]:
    """Each vendor's own domain with its product."""
    found: dict[str, dict[str, Any]] = {}
    for product in _PRODUCTS:
        hosts = [".".join(rule["host"].split(".")[-2:]) for rule in product["rules"]]
        for site in (*product.get("vendor_sites", ()), *hosts):
            if site not in ("cloudfront.net", "org.uk") and "*" not in site:
                found.setdefault(site, product)
    return found


_VENDOR_SITES = _vendor_sites()
_SIGN_IN = re.compile(r"\b(?:log ?in|sign ?in|portal|pay|book)\b")
_NOT_ACCOUNTS = frozenset(_SIGNS["not_accounts"])


def _vendor_of(host: str, path: str) -> dict[str, Any] | None:
    """The product whose vendor gives customers this address, if it is no page of the vendor."""
    if any(r.not_path and r.host.fullmatch(host) and r.not_path.match(path) for r in _RULES):
        return None
    name, _, site = host.partition(".")
    while site and site not in _VENDOR_SITES:
        site = site.partition(".")[2]
    return _VENDOR_SITES[site] if site and name not in _NOT_ACCOUNTS else None


# Plain words inside product names. Alone they name no product.
_COMMON = frozenset(
    "active ball book booking building calculator class club community direct engines flight "
    "forces foundation hotelier inn net now online payments recreation reservation reservations "
    "service studio tennis tools web website".split()
)


def _runs(name: str, first: bool) -> set[str]:
    """Whole words of a name in a row, joined. App Folio and AppFolio meet."""
    words = re.findall(r"[^\W_]+", name.casefold())
    starts = range(1 if first else len(words))
    return {"".join(words[i:j]) for i in starts for j in range(i + 1, len(words) + 1)}


def _pick(
    query: str | None, category: str | None, partial: bool = False
) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]]]:
    """Products that can be recognised, known ones that cannot, and others of the vendor."""
    key = _same_words(query or "")
    begins = _runs(query or "", True)

    def fits(names: Iterable[str]) -> bool:
        plain = [_same_words(name) for name in names]
        if partial and len(key) > 3 and any(name.startswith(key) for name in plain):
            return True
        return not key or any(
            (key in _runs(name, False) and key not in _COMMON) or _same_words(name) in begins
            for name in names
        )

    listed = [p for p in _PRODUCTS if category in (None, p["category"])]
    known = [p for p in listed if fits([p["product"], *p.get("other_names", ())])]
    of_vendor = [
        p
        for p in listed
        if p not in known and key not in _COMMON and key in _runs(p["vendor"], True)
    ]
    # A vendor's name means its main system. A payment page of the vendor proves less.
    known += [p for p in of_vendor if p["role"] == "operations_system"]
    beside = [p for p in of_vendor if p not in known]
    missing: list[Any] = [
        {"product": name, "category": group["category"], "why": group["why"]}
        for group in _NOT_COVERED
        for name in group["products"]
        if category in (None, group["category"]) and fits([name])
    ]
    exact = [p for p in known if key and key in map(_same_words, _names(p))]
    return exact or known, missing, beside


# Words on a button that leads into a program. They are too common to choose pages by.
_BUTTON = re.compile(
    r"\b(?:my account|account|sign up|register|enrol\w*|order (?:now|here|online|a|your)"
    r"|rent (?:now|online|a dumpster)|check availability|reservations?|client area|dashboard"
    r"|pay (?:my|your|a|an|here|now)|bill ?pay|track (?:my|your)|get (?:a|an|your|instant)"
    r" (?:\w+ )?(?:quote|estimate)|shop online|customer area|e ?statements?)\b"
)
_LEADS_INSIDE = re.compile(rf"(?:{_OFFERED.pattern}|{_BUTTON.pattern})")
# Files that every site loads. They say nothing about a program behind a button.
_COMMON_FILES = re.compile(
    r"(?:^|\.)(?:google\w*|gstatic|bootstrapcdn|jquery|jsdelivr|unpkg|cloudflare|cloudflareinsights"
    r"|cloudfront|amazonaws|akamai\w*|fastly|fontawesome|typekit|adobedtm|wp|wordpress|wixstatic"
    r"|parastorage|squarespace(?:-cdn)?|sqspcdn|shopify|shopifycdn|hs-scripts|hs-analytics|hsforms"
    r"|hubspot|hscollectedforms|hs-banner|usemessages|facebook|fbcdn|twitter|twimg|linkedin|licdn"
    r"|pinterest|pinimg|tiktok|youtube|vimeo|vimeocdn|hotjar|clarity|bing|doubleclick|segment"
    r"|mixpanel|fullstory|mouseflow|crazyegg|callrail|calltrk\w*|ctctcdn|mailchimp|mcusercontent"
    r"|list-manage|klaviyo|intercom|intercomcdn|drift|tawk|livechatinc|zdassets|zopim|crisp|userway"
    r"|accessibe|acsbapp|acsbap|audioeye|equalweb|cookieyes|cookiebot|onetrust|cookielaw|termly"
    r"|usercentrics|recaptcha|hcaptcha|sentry(?:-cdn)?|newrelic|nr-data|stripe|paypal|paypalobjects"
    r"|trustpilot|birdeye|podium|elfsight|elfsightcdn|godaddy|secureserver|img1|wsimg"
    r"|multiscreensite|cdn-website|irp-cdn|dudaone|weebly|editmysite|webflow|website-files|unbounce"
    r"|optimizely|visualwebsiteoptimizer|addthis|sharethis|gravatar|polyfill|cdnjs|openstreetmap"
    r"|mapbox|tiles|userback|adroll|taboola|outbrain|liadm|quantserve|scorecardresearch|chimpstatic"
    r"|wpengine|kinstacdn|b-cdn|sitelock|trustedsite|bbb|whatconverts|leadconnectorhq|msgsndr)\."
)


def _scripts_behind(page: _Page, root: str) -> list[_Link]:
    """Outside programs that a page loads, if a login or booking button has no address."""
    label = next((t for t in page.scripted if _LEADS_INSIDE.search(_plain_words(t))), None)
    if not label:
        return []
    found: dict[str, _Link] = {}
    for link in page.links:
        host = _host_of(link.url)
        if (
            link.where == "script"
            and host
            and not _same_site(host, root)
            and not _COMMON_FILES.search(host)
            and not _NOISE.search(host)
            and not _match(link)
        ):
            found.setdefault(host, _Link("script", link.url, label))
    return [*found.values()][:5]


def _software(visit: _Visit, wanted: list[dict[str, Any]], root: str) -> dict[str, JsonValue]:
    names = {p["product"] for p in wanted}
    products: dict[str, dict[str, Any]] = {}
    unknown: dict[str, dict[str, JsonValue]] = {}
    own: set[str] = set()
    others: set[str] = set()
    label, _, above = root.partition(".")
    vendor = _VENDOR_SITES.get(root) or (label in _NOT_ACCOUNTS and _VENDOR_SITES.get(above))
    # A company whose own address is an account of a vendor is a customer of that vendor.
    here = [
        _Page(p.url, "", "", [_Link("site_address", p.url, "")], 0, "", [], None, [])
        for p in visit.pages[:1]
    ]
    for page in [*here, *visit.pages, *visit.redirects]:
        for link in page.links:
            if match := _match(link):
                product, account, shown = match
                name = product["product"]
                if vendor and vendor["vendor"] == product["vendor"]:
                    own.add(name)
                    continue
                if name not in names:
                    others.add(name)
                    continue
                row = products.setdefault(
                    name,
                    {
                        **{k: product[k] for k in ("product", "vendor", "category", "role")},
                        "account": account,
                        "accounts": [],
                        "found_as": link.where,
                        "link_text": link.text or None,
                        "evidence_url": shown,
                        "page_url": page.url,
                        "confidence": product["confidence"],
                        "caution": product["caution"],
                        "links_seen": 0,
                    },
                )
                row["links_seen"] += 1
                row["account"] = row["account"] or account
                if account and account not in row["accounts"] and len(row["accounts"]) < 20:
                    row["accounts"].append(account)
                continue
            parts = urlsplit(link.url)
            host = parts.hostname or ""
            maker = _vendor_of(host, parts.path)
            if maker and (maker["product"] not in names or _same_site(host, root)):
                maker = None
            path = _plain_words(parts.path)
            if host.removeprefix("www.") in _VENDOR_SITES and not _SIGN_IN.search(path):
                continue  # the vendor's own pages
            if (
                link.where not in ("script", "site_address")
                and not _FILE.search(parts.path)
                and host.removeprefix("www.") not in (root, _host_of(page.url))
                and not _NOISE.search(host)
                # A tour of somebody else's product
                and not re.search(r"\bdemo\b", path)
                # Every home that a sister site lists
                and sum(_host_of(url) == host for url in unknown) < 3
                and (
                    maker
                    or _LEADS_INSIDE.search(_link_words(link))
                    or link.where in ("form", "frame", "link_redirect")
                )
            ):
                shown = f"{parts.scheme}://{host}{parts.path}"[:300]
                unknown.setdefault(
                    shown,
                    {
                        "url": shown,
                        "found_as": link.where,
                        "link_text": link.text or None,
                        "page_url": page.url,
                        "possible_product": maker and maker["product"],
                    },
                )
    systems = [p for p in products.values() if p["role"] == "operations_system"]
    double = {
        c for c in (p["category"] for p in systems) if sum(p["category"] == c for p in systems) > 1
    }
    return {
        "products": list(products.values()),
        "more_than_one_system": bool(double),
        "other_products_seen": [*sorted(others)],
        "own_products_ignored": [*sorted(own)],
        "unrecognised_scripts": [
            {
                "url": link.url.split("?")[0][:300],
                "button_text": link.text,
                "page_url": page.url,
            }
            for page in visit.pages[:3]
            for link in _scripts_behind(page, root)
        ]
        if not products
        else [],
        "unrecognised_links": [
            *sorted(unknown.values(), key=lambda row: not row["possible_product"])[:20]
        ],
        "unrecognised_links_total": len(unknown),
    }


# --- claims

_ONES = "one two three four five six seven eight nine".split()
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_VALUE = (
    {word: i + 1 for i, word in enumerate(_ONES)}
    | {word: i + 10 for i, word in enumerate(_TEENS)}
    | {word: 10 * i + 20 for i, word in enumerate(_TENS)}
    | {"a": 1}
)
_TIMES = {"dozen": 12, "hundred": 100, "thousand": 1000, "million": 1_000_000}
_TIMES |= {"k": 1000, "m": 1_000_000}
_SMALL = (
    rf"(?:(?:{'|'.join(_TENS)})[- ](?:{'|'.join(_ONES)})|{'|'.join([*_TEENS, *_TENS, *_ONES])})"
)
_HUNDREDS = rf"(?:{_SMALL}|a) hundred\b(?:(?: and)? {_SMALL}\b)?"
_SPELLED = (
    rf"(?:(?:{_HUNDREDS}|{_SMALL}|a) thousand\b(?:,?(?: and)? (?:{_HUNDREDS}|{_SMALL}\b))?"
    rf"|{_HUNDREDS}|(?:{_SMALL}|a) dozen\b|{_SMALL}\b)"
)
# 1,200 and 1.200 and, with a no-break space, 1 200.
_DIGITS = (
    r"(?:\d{1,3}(?:,\d{3})+|[1-9]\d{0,2}(?:(?:\.\d{3})+|(?:[\u00a0\u2009\u202f]\d{3})+)"
    r"|\d{1,9}(?:\.\d+)?)(?!\d|[,.]\d)"
)
_ANY_NUMBER = re.compile(rf"\d|{_SPELLED}|dozens|hundreds|thousands", re.IGNORECASE)
_OVER = "more than|over|above|exceeding|in excess of|upwards of"
_FLOOR = "at least|(?:a )?minimum of|(?:no|not) (?:fewer|less) than"
_NEARLY = "nearly|almost|close to|approaching"
_UNDER = "under|fewer than|less than"
_CEILING = "up to|as many as|at most|(?:a )?maximum of|(?:no|not) more than"
_MORE = f"{_FLOOR}|{_OVER}"
_LESS = f"{_CEILING}|{_NEARLY}|{_UNDER}"
_ABOUT = "about|around|approximately|approx\\.?|roughly|some|an estimated"
_NUM = (
    rf"(?:\b(?P<word>{_MORE}|{_LESS}|{_ABOUT}|between) )?(?P<mark>[<>]=?(?=\d)|[\u2264\u2265] ?)?"
    r"(?<![\w$€£.,#/:'’–-])"
    rf"(?P<low>{_DIGITS}|{_SPELLED})(?P<scale>k\b|m\b| thousand\b| million\b| hundred\b| dozen\b)?"
    r"(?P<plus> ?\+|[ -]plus\b| or more\b)?(?P<minus> or (?:fewer|less)\b)?"
    rf"(?: ?(?P<between>-|–|—|(?:up )?to\b|and\b) ?(?P<high>{_DIGITS}|{_SPELLED})(?P<plus2> ?\+)?)?"
    r"(?: ?\(\d[\d,]*\))?(?: \(?and (?:growing|counting)\b\)?)?"
)
# A capital word after a number is taken as a make, such as 12 Haas machines, but not one of these.
_NOT_A_MAKE = (
    "street st avenue ave road rd drive dr suite floor blvd and of in with the for to our we years "
    "year hours? days? weeks? months? customers clients projects happy satisfied square sq "
    "percent collection states? counties cities reviews acres? stars? moves jobs seasons? times? "
    "stops? ways?"
).split()
# A capital word that gives a size, as in 26 Foot Trucks, 2 Bedroom Apartments or 5 Axis Machines.
_SIZE = (
    r"gal(?:lon)?s?|foot|feet|ft|inch(?:es)?|yards?|yds?|miles?|tons?|tonnes?|tonnage|lbs?|pounds?"
    r"|kgs?|kilos?|liters?|litres?|barrels?|quarts?|ounces?|oz|cubic|cu|mm|cm|meters?|metres?"
    r"|bed(?:room)?s?|bdrms?|brs?|bath(?:room)?s?|ba|rooms?|stor(?:y|ies|ey|eys)|levels?|units?"
    r"|passengers?|seat(?:er|s)?|doors?|cars?|bays?|m[ae]n|persons?|wheel(?:er|ers|s)?|axis|axes"
    r"|axles?|speeds?|cylinders?|strokes?|phases?|stages?|stations?|heads?|ply|volts?|amps?|watts?"
    r"|kw|kva|hp|horsepower|psi|gpm|cfm|rpm|series|points?|pieces?|degrees?|minutes?"
)
_ALL_NOUNS = "|".join(f"{t['nouns']}|{t['one']}" for t in _WORDS["numbers"].values())
# Class 8 trucks and Ram 3500 trucks hold no count.
_LABEL_BEFORE = re.compile(
    r"\b(?:part|class|level|type|phase|tier|grade|route|suite|unit|no\.?|highway|section|stage"
    r"|model"
    r"|series|ram|ford|chevy|chevrolet|gmc|isuzu|hino|silverado|sierra|transit|half|several"
    r"|hundred|thousand|hundred and|thousand and|point|number|top|best|motel|super|studio|home"
    r"|\d (?:and|or|to)) $",
    re.IGNORECASE,
)


# Any other small word may describe what is counted, as in 200 exceptional, luxury homes. A plural,
# a verb or a joining word may not.
_NOT_A_KIND = (
    "a about across acres? after all also am an and any are as at be been before being both but by "
    "can cents? could customer did do does dollars? down during each either every figures? for "
    "from "
    "gauge had has have he her here his if in including into is it its less may men might miles? "
    "million more most must near no nor not of off on once one or our out over people percent plus "
    "she should since so such than that the their then there these they this those through to "
    "under until up us via was we were what when where which while who whose will with within "
    "without women would you your exchange meeting conference convention event board banquet "
    "dining locker treatment bath rooms? collection"
).split()


def _filler(adjectives: str) -> str:
    """A word that may stand between a number and what it counts."""
    ordered = "|".join(sorted(adjectives.split("|"), key=len, reverse=True))
    never = rf"(?!(?:{'|'.join(_NOT_A_MAKE)}|{_SIZE}|{_ALL_NOUNS})\b)"
    make = rf"{never}(?-i:(?!(?:Meeting|Conference|Convention|Event)\b)[A-Z][\w&'’]*(?:-\w+)*)"
    kind = (
        rf"{never}(?!(?:{'|'.join(_NOT_A_KIND)}|{_SMALL})\b)"
        r"(?-i:[a-z]{3,}\b(?!-)(?:(?<=ous)|(?<=less)|(?<!s)))"
    )
    return rf"(?:(?:{ordered})\b(?!-)|{make}|\w+-[\w-]+|{kind})"


def _topic_pattern(words: dict[str, str]) -> re.Pattern[str]:
    filler = _filler(f"{words['adjectives']}|{_WORDS['common_adjectives']}")
    # Multi-family and commercial units join two kinds. Drivers and trucks are two counts.
    return re.compile(
        rf"{_NUM}(?:(?<=\(\d)\)|(?<=\(\d\d)\))? (?P<unit>(?:{filler}(?:,|(?<!s) and| &)? ){{0,5}}"
        rf"(?P<noun>{words['nouns']}|{words.get('size', '(?!)')}|(?P<one>{words['one']}))\b"
        r"(?: under management\b| managed\b)?)",
        re.IGNORECASE,
    )


# Hundreds of homes gives no number, and it is all that many companies write.
def _loose_pattern(words: dict[str, str]) -> re.Pattern[str]:
    filler = _filler(f"{words['adjectives']}|{_WORDS['common_adjectives']}")
    return re.compile(
        rf"\b(?P<loosely>dozens|(?:(?:tens|hundreds) of )?thousands|hundreds) of "
        rf"(?:(?:our|the|other) )?(?P<unit>(?:{filler}(?:,|(?<!s) and| &)? ){{0,4}}"
        rf"(?P<noun>{words['nouns']})\b(?: under management\b| managed\b)?)",
        re.IGNORECASE,
    )


_LOOSE_TOPICS = {name: _loose_pattern(words) for name, words in _WORDS["numbers"].items()}
_NUMBER_TOPICS = {name: _topic_pattern(words) for name, words in _WORDS["numbers"].items()}
_UNITS_HELD = re.compile(
    rf"\b(?:{_WORDS['numbers']['units_managed']['nouns']}) (?:[\w-]+ ){{0,2}}?(?:owned|managed"
    r"|under management)\b(?! (?:by|with|through|for)\b)",
    re.IGNORECASE,
)
# 1,200 homes nationwide and not 1,200 homes built or 12 homes in Dayton.
_IN_ALL = re.compile(
    r"\W*(?:$|(?:nationwide|worldwide|coast to coast|across|throughout"
    r"|in (?:the )?(?:\d+|over|more than|U\.?S|United|North America|Canada))\b)",
    re.IGNORECASE,
)
_BY_OTHERS = re.compile(
    r"\b(?:owned|operated|managed|run)(?: (?:and|or|&) \w+)? by (?:(?:our|the|its|their|local"
    r"|individual|other) )*(?:members?|clients?|customers?|veterans|investors|partners?|others"
    r"|third|residents|users|landlords|independent)\b",
    re.IGNORECASE,
)
# Hotels near a venue, and hotels a cleaner or a builder works for, are not hotels it manages.
_OTHER_HOTELS = re.compile(
    r"\b(?:near|nearby|nearest|within|surrounding|walking distance|clean(?:s|ed|ing)?|serv(?:es?|ed"
    r"|ic(?:es?|ed|ing))|suppl(?:y|ies|ied)|renovat\w+|built|build|furnish\w*|insur\w+|design\w*"
    r"|paint\w*|install\w*|book(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
_LETS = re.compile(r"\brentals?\b|\bproperty manage|\bfor rent\b|\bapartments\b", re.IGNORECASE)
_LETTING = re.compile(
    r"\b(?:vacation|cabin|condo|cottage|beach|holiday|home|house|property|lodging)s? "
    r"(?:rentals?|properties|management)\b|\brentals\b",
    re.IGNORECASE,
)
_LODGING = re.compile(r"\bhotels?\b|\bhospitality\b|\blodging\b|\bresorts?\b", re.IGNORECASE)
# 12 homes available is a search result. 6 Meeting Rooms are no guest rooms.
_FOUND_NOW = re.compile(
    r"\W*(?:are |currently |now )*(?:available|found|listed|match\w*|results?|showing|vacant"
    r"|for sale)\b",
    re.IGNORECASE,
)
# 14 Additional Hotels is a change and no total.
_VAN_LINE = re.compile(
    r"\b(?P<line>(?-i:(?:Allied|Atlas|Bekins|Mayflower|North ?American|United|Wheaton"
    r"|(?:Paul )?Arpin"
    r"|National|Stevens|Global|Burnham|Clark & Reid|Interstate)"
    r"(?: World ?[Ww]ide| Moving)?) (?:Van ?Lines?|World Group)\b"
    r"|(?-i:Wheaton World ?[Ww]ide(?: Moving)?|Stevens Worldwide|Mayflower Transit|Atlas Van)\b"
    r"|(?-i:Allied|Atlas|Bekins|Mayflower|northAmerican|North American|United|Wheaton|Arpin)"
    r"(?=(?:®|™)? (?:agent|agency|agencies)\b))",
    re.IGNORECASE,
)
_LINE_NAMES = {
    "allied": "Allied Van Lines",
    "atlas": "Atlas Van Lines",
    "bekins": "Bekins Van Lines",
    "mayflower": "Mayflower Transit",
    "north": "North American Van Lines",
    "northamerican": "North American Van Lines",
    "united": "United Van Lines",
    "wheaton": "Wheaton World Wide Moving",
    "arpin": "Arpin Van Lines",
    "stevens": "Stevens Worldwide Van Lines",
}
_SOME_LINE = re.compile(
    r"(?:\W*(?:Headquartered|Based|Located) in [^.;]{2,60}, )?\W*(Allied|Atlas|Bekins|Mayflower"
    r"|North ?American|United Van|Wheaton|Arpin|Stevens)\b"
)
_AGENT_OF = re.compile(
    r"\b(?:agents?|agency|affiliates?|affiliated|members?|representatives?|partnered|partners?"
    r"|franchisee)"
    r"\W+(?:(?:for|of|with|to|the|both|a|an|world|leading|largest|nation['\u2019]s"
    r"|national)\W+){0,5}$"
    r"|\brepresent(?:s|ing)?\W+(?:the\W+)?$",
    re.IGNORECASE,
)
_LINE_AGENT = re.compile(
    r"(?:®|™)?,?(?: Inc\.?)?\W+(?:(?:authorized|interstate|local|full[- ]service|premier|quality"
    r"|top|the|an?|is"
    r"|our|van line|moving|certified|official|award-winning)\W+){0,3}(?:agents?|agency)\b",
    re.IGNORECASE,
)
_ADDED = re.compile(r"(?:additional|more|extra|other|further|fewer)\b", re.IGNORECASE)
_IN_CARE = re.compile(
    r"\W*(?:(?:are|is) )?(?:now |currently )?(?:under|in) (?:our )?management\b", re.I
)
_CARE_WORDS = re.compile(r"\bmanag|\bportfolio\b|\bunder our care\b", re.IGNORECASE)
# An installation crew of four and an office staff of 30 are a part of the staff.
_PART_OF_STAFF = re.compile(
    r"\b(?:install\w*|office|sales|management|leadership|executive|support|service|field|admin\w*"
    r"|warehouse|design|engineering|maintenance|dispatch|marketing|production|accounting|core"
    r"|ownership"
    r"|founding|night|day) (?:staff|team|crew|force|personnel)\b[^.;,]{0,30}$",
    re.IGNORECASE,
)
_END = r"(?=\s*(?:$|[.,;:!)]|(?:and|to|that|who|with|in|across|is|are|at|plus|serving|strong)\b))"
# A fleet of 45, and a fleet that has grown to 45.
_GROUPS = {
    name: re.compile(
        rf"\b(?P<unit>{words['fleet']}|(?:{words['group']})(?: size)?(?= (?:\w+ ){{0,3}}?"
        r"(?:number|total|to|at)))(?:(?: has| have| now| currently| recently)*"
        r" (?:numbers?|totals?|grown to|grew to|expanded to|increased to|stands at))?"
        rf" {_NUM}{_END}",
        re.IGNORECASE,
    )
    for name, words in _WORDS["numbers"].items()
    if "fleet" in words
}
# A 45-truck fleet and a 12-location group.
# Our 15 bay truck repair shop is written with or without the hyphen. One machine shop is no count.
_HYPHENED = {
    name: re.compile(
        rf"{_NUM}{'[- ]' if words.get('spaced') else '-'}"
        rf"(?P<unit>(?:{words.get('joined', words['one'])}) "
        rf"(?:(?!(?:and|or|of|in|at|for|to|with|from)\b)[\w-]+ ){{0,3}}?"
        rf"(?:{words.get('bodies', '(?!)')}|company|business"
        r"|operation|operator|firm|group|chain|network)\b)",
        re.IGNORECASE,
    )
    for name, words in _WORDS["numbers"].items()
}
# The club has 8 indoor and 6 outdoor courts, and the first number stands without its noun.
_HALVES = re.compile(
    rf"{_NUM} (?P<unit>(?:indoor|outdoor|hard|clay|grass|covered|lighted|lit)(?: [a-z-]+){{0,2}}?)"
    rf"(?=,? (?:and|&|\+|plus) (?:{_DIGITS}|{_SPELLED}) (?:[\w-]+ ){{1,4}}?courts?\b)",
    re.IGNORECASE,
)
_CREW = re.compile(
    rf"{_NUM}[- ](?P<unit>(?:person|employee|member|man) (?:team|crew|staff|company|workforce"
    r"|shop|firm)\b)",
    re.IGNORECASE,
)
_YEARS = re.compile(
    rf"(?:\bin business (?:for )?)?{_NUM} "
    r"(?P<unit>years?(?: (?:in|of)(?: continuous)? business\b)?)",
    re.IGNORECASE,
)
_YEAR = r"(?P<year>1[7-9]\d\d|20\d\d)\b(?![\w-])"
_FOUNDED = re.compile(
    rf"\b(?P<verb>founded|created|established|est\b\.?|incorporated|formed|started|opened|began"
    rf"|launched|born)(?P<between>[^.\d;?!]{{0,60}}?){_YEAR}",
    re.IGNORECASE,
)
_YEAR_FIRST = re.compile(
    r"^(\d{4})[ :\u2013-]+((?:year )?(?:founded|established|incorporated))(?=$| by\b)",
    re.IGNORECASE,
)
# In 1987, John founded the company.
_IN_YEAR = re.compile(
    r"^\W*(?:back |way back )?(in) ((?:1[7-9]|20)\d\d),? ([^;]*?\b(?:founded|established"
    r"|incorporated|formed|started|opened|began|launched)\b[^.,;]*)",
    re.IGNORECASE,
)
_FIRM = r"(?:company|business|firm|group|practice|agency|shop|brewery|school|club|family business)"
# What began as one truck has grown to 45. The company speaks of itself.
_WHAT_BEGAN = re.compile(
    r"\W*(?:(?:from|after) [^.;]{1,80}?,? )?what (?:began|started|was)\b[^.;]{1,160}?\b(?:has"
    r"|have|had|is|are)"
    r"(?: \w+ly| now| since)* (?:grown|expanded|become|evolved|blossomed|now)\b",
    re.IGNORECASE,
)
_BODY = r"(?:fleet|team|staff|crew|network|portfolio|family|group|workforce|chain|total|roster)"
# What may stand between started and the year. We started using electric trucks is another story.
_STARTED = re.compile(
    rf"(?: (?:up|out|(?:our|its|the|their) doors|(?:our|the|this) {_FIRM}|operations|operating"
    r"|trading|business|life|small|as an? (?:[\w-]+ ){1,4}?|with (?:[\w-]+ ){1,4}?"
    r"|by (?:[\w-]+ ){1,4}?|in (?:[\w-]+,? ){1,3}?)\b,?)*"
    r"\W*(?:way |back |way back )?(?:in|on|around|circa)?\W*(?:\w+ )?",
    re.IGNORECASE,
)
_FOUNDED_HOW = re.compile(
    rf"\W*(?:$|(?:by|as|in|on|with|at|near|from|under|back|way|right|over|during|around|circa|c"
    rf"|(?:our|the|this) (?:[\w-]+ )?{_FIRM})\b)",
    re.IGNORECASE,
)
_PERSON = re.compile(
    r"\b(?:he|she|his|her|my|ceo|president|manager|chef|doctor|career)\b", re.IGNORECASE
)
_PLAIN = re.compile(
    r"\W*(?:(?:the|an?|we|it|all|was|were|and|or|first|originally|proudly|family|locally|veteran"
    r"|woman|owned|operated|company|business|firm|year)\W+)*",
    re.IGNORECASE,
)
# Our history dates back to 1974.
_ROOTS = re.compile(
    rf"\b(?:history|roots|story|beginnings?|origins?|heritage|{_FIRM})\b(?: can)?(?: be)?"
    rf"(?: (?:dates?|dating|goes|go|reach(?:es)?|stretch(?:es)?|traced?))?(?: all the way)?"
    rf"(?: back)? to (?:the year )?{_YEAR}",
    re.IGNORECASE,
)
_SINCE = re.compile(
    r"\bsince(?: (?:(?P<start>(?:our|its|the company['\u2019]s) (?:founding|inception|establishment"
    rf"|start|beginnings?))|opening) in)? {_YEAR}",
    re.IGNORECASE,
)
# In 2014 two firms combined to form this one.
_MERGED = re.compile(
    r"\b(?:combined|merged|united|joined (?:forces|together)|came together)\b[^.;]{0,30}?"
    r"\bto (?:form|create|become) ",
    re.IGNORECASE,
)
_NEAR_YEAR = re.compile(r"\bin (?P<year>1[7-9]\d\d|20\d\d)\b(?![\w-])", re.IGNORECASE)
_EXPLICIT = re.compile(r"\b(?:founded|established|incorporated|founding\s?date)\b", re.IGNORECASE)
_SINCE_WORK = re.compile(
    r"\b(?:business|owned|operat\w+|family|trusted|serving|served|moving|building|manufacturing"
    r"|making|providing|quality|tradition)\b",
    re.IGNORECASE,
)
# Since 1985 we have led the trade. Since 2019 we have been carbon neutral is another story.
_HAS_DONE = (
    r"\W*(?:['\u2019]ve| have| has) (?:\w+ly )?(?:led|helped|supported|provided|served|built|made"
    r"|manufactured|moved|delivered|distinguished|been (?:a|an|the|in business|family|locally"
    r"|serving|helping|providing|making|building|moving|delivering|your|designing|fabricating"
    r"|producing|creating|crafting|manufacturing|cleaning|repairing|installing|growing|roasting"
    r"|baking|brewing|selling|operating|managing|transporting|hauling|distributing|supplying"
    r"|dedicated|committed)) "
)
_SINCE_OTHER = re.compile(
    r"\b(?:(?:our|the|this|his|her) building|not|never|been (?:\w+ )?members?|members? of"
    r"|member since"
    r"|(?:an?|proud|active) (?:\w+ )?member|accredited|certified|licensed|rated"
    r"|partner|customer|client|worked|joined|president|ceo|he|she|his|her|offer\w*"
    r"|accept\w*|added|using|with (?:us|the (?:company|team))|bbb|better business"
    r"|state[- ]to[- ]state|(?<!family )leadership since|relocated|reopened|rebuilt)\b|\bA\+(?= )",
    re.IGNORECASE,
)
# Our family has owned the hotel since 1976, and the hotel can be older.
_OWNERS_SINCE = re.compile(
    r"\b(?:has|have) (?:proudly )?owned\b[^.;]{0,60}$"
    r"|\b(?:same|current|present|new) (?:[\w-]+ )?owner(?:s|ship)?\b[^.;]{0,30}$"
    r"|\b(?:family|sole) owners?\W*$",
    re.IGNORECASE,
)
# The resort is managed by Globex, a family firm that has hosted guests since 1974.
_RUN_BY = re.compile(r"\b(?:managed|operated|run|owned) by (?-i:[A-Z])[^.;]*,", re.IGNORECASE)
_DEALER = re.compile(r"\b(?:dealers?|distributors?|resellers?|agents?|sponsors?)\b", re.IGNORECASE)
_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.?)"
)
# Founded November 10, 2008 is read as founded 2008.
_DAY = re.compile(
    rf"\b(?:the )?{_MONTH}(?: \d{{1,2}}(?:st|nd|rd|th)?)?,? (?:of |in )?(?=(?:1[7-9]|20)\d\d\b)"
)
# Family owned since the 1950s.
_SINCE_DECADE = re.compile(
    r"\bsince the (?:(?:early|mid|late)[- ])?(?P<year>(?:1[7-9]|20)\d0)['\u2019]?s\b", re.IGNORECASE
)
# Pat has been serving Dayton since 1974, and so has the church.
_HAS_SUBJECT = re.compile(
    r"^(?P<who>[^,;]*?)(?:['\u2019]s been|\b(?:has|have|had|is|are|was|were)\b)"
)
_OUR_FIRM = re.compile(
    rf" (?:[\w-]+ ){{0,3}}?(?:{_FIRM}|{_BODY}|doors|products?|goal|mission)\W*", re.IGNORECASE
)
_FIRST_THE = re.compile(r"\W*(?:the|this|that) (?P<who>(?:[a-z][\w'\u2019-]*\W+){1,4})")
_ORGANISED = re.compile(
    rf"\b(?:{_FIRM}|organi[sz]ation|association|group|brand|team|family|nonprofit|non-profit|hotel"
    r"|carrier|manufacturer|contractor|dealership|winery|bakery|farm|union|society|institute)\b",
    re.IGNORECASE,
)
_NOT_FOUNDING = re.compile(
    r"\b(?:second|third|new|another|additional|branch|office|location|division|program"
    r"|foundation|scholarship|website|app|blog|podcast|award|store|warehouse|shop at|building"
    r"|career|restaurant|plant|factory|itself)\b",
    re.IGNORECASE,
)
# Founded in 2021, the Globex Foundation supports schools.
_A_CHARITY = re.compile(
    r"\W*(?:the |our )?(?P<name>[^.,;]{0,40}?\b(?:foundation|scholarship|fund))\b", re.IGNORECASE
)
_THEN_ANOTHER = re.compile(
    r",? (?:our|the|this|his|her) (?:[\w'’-]+ ){0,2}?(?:store|branch|office|location|warehouse"
    r"|restaurant|building|plant|factory|division)\b",
    re.IGNORECASE,
)
_COMPANY_WORD = re.compile(rf"\b(?:the|this) {_FIRM}(?: was| has been)?\W*$", re.IGNORECASE)
# US is a country in most lines, so only us in small letters is the company.
_OWN = r"\b(?:we|our|ours|(?-i:[Uu]s))\b"
# A $500M collection of homes is the company's own, and $200 a month is a price.
_A_PRICE = r"\$(?! ?\d[\d.,]*(?:[MB]\b| ?(?:million|billion)\b))"
_OTHERS = re.compile(
    r"\b(?:you|your|yours|clients?|customers?|guests|compan(?:ies|y's)|businesses|organizations"
    r"|(?:fleets|portfolios) (?:of|with|from|up)|competitors?|others|industry(?!-)|average"
    r"|suppliers?|vendors?"
    r"|partners?|accepting|sold|sell|sale|stock|inventory|repair(?:ed)?|install(?:ed)?|delivered"
    r"|completed"
    r"|cleaned|renovated|remodeled|moved|serviced|helped|help|hire|hiring|seek|seeking"
    r"|looking for|need(?:s|ed)?|recommend|requir\w+|want|minimum|maximum|per|each|every|send"
    r"|dispatch|hourly|hour|bedrooms?|prices?|priced|starting at|insure[ds]?|trusts?"
    r"|rel(?:y|ies)|uses?|cho(?:o|)se|depend|count on)\b|\bone of $"
    rf"|{_A_PRICE}",
    re.IGNORECASE,
)
# The same after we or our, where the verb decides and a repair shop may speak of itself.
_THEIRS = re.compile(
    r"\b(?:you|your|yours|clients?|customers?|guests|compan(?:ies|y's)|businesses|organizations"
    r"|(?:fleets|portfolios) (?:of|with|from|up)|competitors?|others|industry(?!-)|average"
    r"|suppliers?"
    r"|vendors?|partners?|(?:sister|parent) company|affiliates?|help\w*|recommend|requir\w+"
    r"|minimum|maximum|per|each|every|prices?|insure[ds]?|platform|software|app|contracts?"
    r"|agreements?|relationships?|access to|can|could|able to|capacity|capable)\b|\bone of $"
    rf"|{_A_PRICE}",
    re.IGNORECASE,
)
# Verbs that say the company has what follows. We wash 200 trucks has none.
_KEEPS = (
    r"\b(?:have|has|had|are|is|am|was|were|been|owns?|owned|runs?|running|ran|operat(?:es?|ed|ing)"
    r"|manag(?:es?|ed|ing)|overs(?:ees?|aw|eeing)|employ(?:s|ed|ing)?|keeps?|leas(?:es?|ed)"
    r"|includ(?:es?|ing)|comprises?|consists? of|boasts?|features?|offers?|numbers?|totals?"
    r"|encompass(?:es|ing)?|spans?|spanning"
    r"|grown|grew|expanded|increased|reached|uses?|started|began|maintains? (?:an?|our))\b"
    r"|['’](?:ve|re)\b"
)
_OWN_VERBS = {
    topic: re.compile(
        rf"\b(?:{_WORDS['numbers'].get(topic, {}).get('verbs', '(?!)')})\b|{_KEEPS}", re.IGNORECASE
    )
    for topic in _TOPICS
}
# We are one of the largest companies, and Globex is your moving partner. Both are the company.
_SELF = re.compile(
    r"(?:\b(?:is|are|am|be|being|become|became)|['\u2019](?:re|m)) (?:now |today |proud to be )*"
    r"(?:(?:one of|among) (?:(?!(?:to|for|of|with|that|who|by|serving|helping)\b)"
    r"[\w'\u2019&#-]+,? ){1,12}?(?:companies|firms|providers|carriers"
    r"|businesses|manufacturers|contractors|operators|organi[sz]ations|brands)"
    r"|(?:(?!\b(?:our|its|their|to|of|for|with|by|and)\b)[^.;,]){0,60}?\bpartner(?=,))(?= |,)",
    re.IGNORECASE,
)
# Beyond our own resources, the Atlas family operates 500 offices. Another subject took over.
_NEW_SUBJECT = re.compile(r",\s+(?:the|an?|their|its)\s+(?-i:[A-Z])[^,]*$", re.IGNORECASE)
# You will have access to a fleet of 12 aircraft says what the company offers.
_YOU_GET = re.compile(
    r"\b(?:you|members|students|guests|renters|pilots|owners|players)\b[^.;,]{0,24}?"
    r"\b(?:access to|enjoy|choose from|train in|rent|fly|play on)\b(?P<rest>[^.;]{0,70})$",
    re.IGNORECASE,
)
_BEFORE_VERB = r"(?:\s|\w+ly\b|now|also|still|just|today|then|together|both|all|do)*"
# We usually use 2 trucks. Our crew sends 3 trucks for a large home.
_USUAL = re.compile(
    r"\b(?:typically|usually|normally|generally|often|sometimes|on average|as many as needed)\b",
    re.IGNORECASE,
)
_PER_JOB = re.compile(
    r"[^.;,]{0,20}\b(?:for|on|to|at|per) (?:an?|each|every|your)(?: [\w-]+){0,3}"
    r" (?:home|house|apartment|move|job|project|visit|site|event|order)\b",
    re.IGNORECASE,
)
# What may not stand between such a verb and the number.
_NOT_KEPT = re.compile(
    r"\b(?!operating|running|managing|employing|including|totaling|numbering)\w+ing"
    r"(?: in| at| for| with| across)?\W*$"
    r"|\b(?:sold|built|lost|laid|laid off|sent|taught|bought|made|won|seen|done|taken|put|brought"
    r"|given|driven)\W*$"
    r"|\b(?:that|which|who) (?!have|has|are|is|own|run|operate|manage|employ)\w+(?: \w+){0,2}\W*$"
    r"|\bto (?!an?\b|the\b|our\b)[a-z]+(?: and [a-z]+)?(?: all| the)?\W*$"
    r"|\b(?:for|by|among|between|through|onto|on|under)\W*$"
    r"|\b(?:available|found|carried|featured|used|sold|stocked|installed|served|offered|displayed"
    r"|trusted) (?:in|at|by)\W*$"
    rf"|\bthe (?!(?:{_BODY}|owners?|operators?)\b)\w+ of\W*$",
    re.IGNORECASE,
)
# Our 45 trucks, our dedicated 12 mechanics, our fleet of 45, our 2 crews and 9 vans.
_DIRECT = re.compile(
    rf"(?:['’]s)?\W*(?:(?:{_WORDS['common_adjectives']}|with|at|in|all|these|latest|very|its"
    r"|very own)\W+)*"
    rf"|(?:['’]s)? (?:(?!(?:an?|the)\b)[\w-]+ ){{0,3}}{_BODY} (?:of|with)\W*"
    r"| (?:[\w-]+ )?(?:collection|portfolio|fleet) [\u2013\u2014-] "
    r"|,? an? [^.;]{0,60} (?:with|of)\W*|[\w\s'’-]{0,40}[:(]\s*"
    rf"|(?:[\w\s'’-]{{0,40}}:)?\W*(?:{_DIGITS}|{_SPELLED})(?:[^.;]*(?:,|\band|&|\bplus|\bwith|\()"
    r"| (?:[\w-]+ )?(?:\w+s|people|staff) (?:in|at|across))\W*",
    re.IGNORECASE,
)
_FROM_SITES = re.compile(
    r"\b(?:from|out of|at all|at any|(?:based|located|stationed) (?:at|in|across))(?: of)?(?: the)?"
    r"\W*$",
    re.IGNORECASE,
)
# Our movers are based at 45 locations. Our kiosks are located in 45 stores of somebody else, and
# our guards are stationed at 45 warehouses of somebody else.
_PLACED = re.compile(
    r"\b(?P<how>based|located|stationed|placed|housed|embedded|deployed|assigned|present)"
    r" (?P<at>at|in|inside|within|across)(?: [\w-]+)?\W*$",
    re.IGNORECASE,
)
_ANY_SITE = re.compile(r"\b(?:locations|offices|branches)$", re.IGNORECASE)
_PEOPLE = re.compile(
    rf"\b(?:{_BODY}|{_FIRM}|{_WORDS['numbers']['technicians']['nouns']}"
    rf"|{_WORDS['numbers']['employees']['nouns']}|movers|drivers|agents|experts|advisors"
    r"|specialists|managers|crews|teams|engineers|cleaners|operators|representatives)\b",
    re.IGNORECASE,
)
# With 200 locations nationwide, you can find the right crew. The number belongs to the speaker.
_YOU_FIND = re.compile(
    r"(?:(?!\b(?:networks?|partners?|participating|accept\w*|choose|part|join\w*)\b)[^.;]){0,50}?"
    r",? you(?:['\u2019]ll| can| will| are sure to)(?: \w+ly)? find (?:us|one"
    r"|(?:an?|the right|the nearest|your (?:local|nearest)) (?:[\w-]+ ){0,2}?(?:location|office"
    r"|branch|store|shop|clinic|crew|team|technician|mover|plumber))\b",
    re.IGNORECASE,
)
_WITH = re.compile(r"(?:\b[A-Z][\w.]*|\b\d{4}|\b(?:state|county|region|area)) with\W*$")
# We move freight with a fleet of 45 trucks. We sell to carriers with 45 trucks is another matter.
_HAULS = re.compile(
    r"\W*(?:\w+ly )?(?:move|haul|deliver|transport|ship|carry) (?:(?!to |for )[\w,-]+ ){0,6}?"
    r"with (?:an? (?:[\w-]+ ){0,3})?(?:fleet of )?",
    re.IGNORECASE,
)
_FROM_START = re.compile(
    r"\W*(?:proudly |now )*(?:serving|open|operating|delivering|shipping|working|equipped)\b",
    re.IGNORECASE,
)
# A bare line such as Equipment: 6 Haas mills, 2 lathes. Any other word may name somebody else.
_FRAGMENT = re.compile(
    rf"\W*(?>(?:acquiring|developing|with|now|today|currently|the|an?|of|and|or|there|are|is"
    rf"|{_BODY}|managing|operating"
    r"|running|employing|owning|overseeing|including|size|company|companies|business|firm|number"
    r"|equipment|facility|machines?|machinery|capabilities|employees|trucks|locations|headcount"
    r"|family|owned|proudly|celebrating|spanning|it['\u2019]s|some|combined|featuring|having"
    r"|totaling|office|home|to|all|equipped)\W+"
    rf"|\b(?:{_DIGITS}|{_SPELLED})[^.;!?]{{0,50}}?(?:,|\band\b|&|\bplus\b|\bwith\b|\bacross\b"
    rf"|\bin\b"
    r"|\bat\b)\W*)*+"
    r"|(?:[\w-]+ ){0,5}(?:company|firm|business|manufacturer|carrier|contractor|agency) with\W*",
    re.IGNORECASE,
)
# With 45 trucks and 6 depots, we haul for Ohio.
_WITH_FIRST = re.compile(
    r"\W*(?:[\w '\u2019-]{1,40}: *|as (?:an?|the) (?:[\w-]+ ){1,5})?with\b"
    r"(?:(?!\b(?:competition|market|area|population|homes? sold)\b)[^.;]){0,90}$",
    re.IGNORECASE,
)
_SERVING_AT = re.compile(
    r"\W*(?:proudly |now )*serving\b[^.;]{0,80} (?:at|from|with|through|out of)(?: our)?\W*$", re.I
)
_SPLIT = "The number is written with a space and may be a part of a larger one."
_AT_ONCE = "It counts work, customers or goods on offer, not what the company has."
_OVER_TIME = re.compile(
    r"[^.;,]{0,25}\b(?:for (?:sale|rent|lease|hire)|in (?:stock|inventory)|on the lot|now available"
    r"|available (?:now|near|for (?:sale|rent|lease))|per [a-z]+"
    r"|(?<!grow )(?<!growing )(?:an?|each|every) (?:day|night|week|month|year))\b",
    re.IGNORECASE,
)
# One property at a time, and from one location to another.
_NOT_A_COUNT = re.compile(
    r"\W*(?:at a time\b|to (?:another|the (?:next|other)|a new)\b|types?\b|days?\b"
    r"|hours?\b|to (?:tour|try|see|know|explore|eat at|watch|check out)\b)",
    re.IGNORECASE,
)
_OF_THE_BRAND = re.compile(r"\W*in the (?:brand|world|industry|entire system)\b", re.IGNORECASE)
_NO_TOTAL = re.compile(
    r"\b(?:best|top(?!-)|hottest|coolest|must-\w+|favou?rite|reasons|tips|ways)\b", re.IGNORECASE
)
_BUILT_THEN = re.compile(
    r"[^.;]{0,40}\b(?:were (?:built|added|constructed|opened|finished)"
    r"|and (?:then )?continued)\b",
    re.IGNORECASE,
)
# They began to close hundreds of stores. We close our 14 shops on Sundays ends nothing.
_ENDED = re.compile(
    r"\b(?:(?<!\bwe )close|clos(?:ed|ing)|sold|selling|shut|lost|demolish\w+)(?: down)?\W*$"
    r"|\b(?:sold|lost|demolished|(?P<shut>closed|shut))(?: down| off)?"
    r"(?: (?:all|of|our|its|the|these))+\W*$",
    re.IGNORECASE,
)
_FOR_GOOD = re.compile(
    r"\W*$|(?!.*(?<!never )reopen).*\b(?:permanent\w*|for good|forever|last|never|(?:19|20)\d\d)\b",
    re.IGNORECASE,
)
_FOR_A_TIME = re.compile(
    r"\b(?:early|today|tomorrow|tonight|for the (?:day|week|night|season|winter|summer)|reopen\w*"
    r"|temporar\w+|weekends?|\w+days?|christmas|thanksgiving|easter|new year\w*|holidays?|noon"
    r"|\d{1,2}(?::\d\d)? ?[ap]\.?m|\d{1,2}(?:st|nd|rd|th)"
    r"|(?:jan|feb|mar|apr|may|june?|july?|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2})\b",
    re.IGNORECASE,
)
_OVER_YEARS = re.compile(r"\W*(?:over|through|throughout) the (?:years|decades)\b", re.IGNORECASE)
_HISTORY = re.compile(r"\b(?:history|timeline|milestones)\b", re.IGNORECASE)
_GREW = re.compile(
    r"\b(?:(?<!has )(?<!have )(?<!['’]ve )(?<!now )(?:grew|expanded)|opened|reached"
    r"|spread)\b[^.;]{0,40}$",
    re.IGNORECASE,
)
_PRESENT_HOME = re.compile(
    r"\b(?:present|current|brand[- ]new)\b(?: (?:location|home|facility|site|address"
    r"|building))?[,;:]?"
    r"(?: an?)?\W*$",
    re.IGNORECASE,
)
# This rental is spread across two homes tells of one place to stay.
_A_PLACE = "The sentence counts places and not what the company manages."
_ONE_HOME = re.compile(
    r"\W*(?:this|the|an?|each|every|our) "
    r"(?:(?!portfolio|collection|company|family|team)[\w'\u2019-]+,? ){0,6}?"
    r"(?:rental|home|property|villa|cabin|cottage|condo|house|retreat|estate|compound|lodge|chalet)"
    r"\b,? (?:\w+ly )?(?:is|has|includes?|features?|offers?|spans?|spread|consists|comprises?"
    r"|combines|with|sleeps)\b[^.;]*$",
    re.IGNORECASE,
)
_FEES = re.compile(
    rf"\d ?%(?!\+? (?:average |annual )?occupan)|{_A_PRICE}|\bfees?\b", re.IGNORECASE
)
# I began with my own homes and now manage 14 properties.
_I_NOW = re.compile(r"\bI\b[^.;]{0,120}\b(?:now|currently) (?:own|manage|operate|run)\W*$")
_GROWING_FROM = re.compile(
    r"\W*(?:(?:despite|after|since|by|while) )?growing from\b[^.;]{1,60} to\W*$", re.IGNORECASE
)
_FOR_YOU = re.compile(r"\W*to (?:serve|meet|handle|support) your\b", re.IGNORECASE)
_THE_PLANT = re.compile(r"(?:^|[.!:] ?)(?:the|this|our) (?:[\w-]+,? ){0,3}$", re.IGNORECASE)
_IS_A_PLANT = re.compile(
    r"\W*(?:[\w-]+ ){0,3}(?:facility|plant|factory|building|bakery"
    r"|kitchen)\b(?![^.;]*\b(?:project|client"
    r"|customer|built for|constructed for|erected)\b)",
    re.IGNORECASE,
)
_EVERY_DAY = re.compile(r"[^.;,]*\b(?:on the (?:road|move)|(?:each|every) \w+)\b", re.IGNORECASE)
# We manage buildings with 20 units says how large one building is.
# Aircraft reserved for delivery in 2029 are not there yet.
_ORDERED = re.compile(
    r"[^.;]{0,60}\b(?:on order|for delivery|to be delivered|(?:arriv|com|open)ing (?:soon|in)"
    r"|coming(?! back))\b",
    re.IGNORECASE,
)
# During his 13 years there, the company grew to 525 hotels.
_A_PERSON = re.compile(
    r"\bsince (?:he|she|taking|joining)\b"
    r"|\b(?:during|in|over|throughout) (?:his|her) (?:\w+[ -]){0,3}(?:years?|time|tenure|career"
    r"|role)\b"
    r"|\b(?:prior to|before) (?:joining|that)\b|\b(?:he|she) (?:previously|formerly)\b",
    re.IGNORECASE,
)
_EACH_ONE = re.compile(
    rf"^(?:(?!\b(?:{_SPELLED}))\D)*\b(?:properties|buildings|communities|complexes|homes|houses|associations|hoas"
    r"|developments|sites|an? (?:[\w-]+ ){0,3}?(?:property|building|community|complex|association"
    r"|hoa))\b[^\d.;,]{0,30}\b(?:with|of|from|between)\W*$"
    r"|^[^\d]*\b(?:at|in|inside)\W*$",
    re.IGNORECASE,
)
_DONE_TO = re.compile(
    r" (?!(?:managed|owned|operated|located|based|dedicated|equipped|staffed|certified|licensed"
    r"|trained|employed|leased|combined|spread|maintained|united|situated|nestled|surrounded|placed"
    r"|certified|composed|comprised|covered|heated|lighted|resurfaced|designed|dispersed|stationed)\b)\w+ed\b"
    r"| (?:was|were|got)\b",
    re.IGNORECASE,
)
# We washed 3,000 trucks is work done, and our dedicated 12 mechanics is not.
_OWN_ED = (
    r"(?!(?:need|invested|owned|operated|managed|employed|reached|expanded|increased|dedicated"
    r"|certified"
    r"|licensed|trained|skilled|experienced|talented|seasoned|branded|wrapped|refrigerated"
    r"|maintained|located|based|combined|insured|bonded|advanced|united|started|equipped|staffed"
    r"|red|shed)\b)"
)
_WORK_DONE = re.compile(
    rf"(?:\b(?:have|has|had)|['’]ve) (?:\w+ly |also |now |since )*{_OWN_ED}\w+ed\b"
    rf"|\b{_OWN_ED}\w+ed\W*$",
    re.IGNORECASE,
)
_NO = re.compile(r"(?:\bnot\b|n['’]t\b|\bno longer\b|\bnever\b)(?! (?:only|just)\b)", re.IGNORECASE)
# Founded in 1974, we are a family firm with 45 trucks. The number is today's.
_NO_TURN = (
    r"(?:(?!\b(?:is|are|has|have|now|today|currently|serves?|operates?|runs|employs?|owns"
    r"|manages?)\b)"
    r"[^.;])"
)
_PAST = re.compile(
    rf"\b(?:started|began|founded|established|(?:grew|grown|expanded|went)(?! (?:in)?to\b))\b"
    rf"{_NO_TURN}{{0,40}}\b(?:with|from|as)\b(?:(?! to )[^.;]){{0,15}}$"
    rf"|\b(?:started|began|founded|established)\b{_NO_TURN}{{0,60}}\b(?:with|had) (?:just |only )?"
    rf"(?:{_DIGITS}|{_SPELLED})(?:(?! to )[^.;]){{0,40}}\band\W*$"
    r"|\b(?:used to|once|originally|initially|formerly)\b[^.;]{0,40}$"
    r"|(?:\b(?:have|has)|['’]ve) (?:\w+ly )?(?:managed|owned|operated)\b[^.;]{0,30}$"
    r"|(?:\b(?:have|has)|['’]ve) had the (?:honou?r|privilege|pleasure) of [^.;]{0,50}$"
    r"|\bhad (?:grown|expanded|risen|increased)\b[^.;]{0,30}$"
    r"|^\W*(?:by|in) (?:19|20)\d\d,? [^.;]{0,60}\b(?:grew|expanded|reached|opened)\b[^.;]{0,30}$"
    rf"|\b(?:started|began|founded|opened)\b{_NO_TURN}{{0,90}}\bwith\W*$"
    r"|\bto (?:start|open|launch|found|begin) [^.;]{0,60}\bwith\W*$"
    r"|\bopened [^.;]{0,20}\b(?:19|20)\d\d with\W*$"
    rf"|\b(?:started|began)\b{_NO_TURN}{{0,80}}\bin (?:an?|the)\W*$"
    r"|\bin (?:19|20)\d\d,? [^.;]{0,40}\b(?:had|was|were|operated|ran)\b[^.;]{0,20}$",
    re.IGNORECASE,
)
# Founded in 1974, with 45 trucks, Globex serves Ohio. Nobody can say from when the trucks are.
_FROM_WHEN = re.compile(
    r"\W*(?:founded|established)\b[^.,;]{0,40}\d{4}, with (?!just|only|a\b|one\b)", re.IGNORECASE
)
_WORK_TOTAL = re.compile(
    r"(?:(?:\b(?:have|has|had)|['’]ve) (?:\w+ly )?|^\W*)"
    r"(?!expanded|reached|employed|managed)\w+ed $",
    re.IGNORECASE,
)
# 12 locations to serve you is still about the company.
_SERVES_YOU = re.compile(r"\b(?:serve|help|near|for|to|reach) you\b", re.IGNORECASE)
_NOW = re.compile(r"\b(?:now|today|currently|presently)\b[^.;]{0,30}$", re.IGNORECASE)
_PLANNED = re.compile(
    r"\b(?:plans?|planning|goal|aims?|aiming|target|hopes?|hoping|expects?|expecting"
    r"|will (?:\w+ly |soon |also |then )?(?:have|operate|run|own|manage|employ|open|add|grow|reach"
    r"|expand|be)|on track|growing to)\b[^.;]{0,50}$",
    re.IGNORECASE,
)

_CERTIFIED = r"certified|accredited|certifications?|certificates?|accreditations?"
_STATE = re.compile(
    # A line can run into the next, as in CertifiedCAGE 0AA00.
    rf"\b(?P<certified>(?:{_CERTIFIED})\b|(?-i:Certified(?=[A-Z])))|\b(?P<registered>registered|registration)\b"
    r"|\b(?P<audited>audit(?:ed)?|attest(?:ed|ation)|examination|report)\b"
    r"|\b(?P<compliant>complian(?:t|ce)|compl(?:y|ies)|conform\w*|adher\w+|meets?|accordance"
    r"|aligned)\b",
    re.IGNORECASE,
)
_DESCRIBES = re.compile(
    r"certified|accredited|audited|attested|registered|compliant|compl(?:y|ies)|conform(?:s|ed|ing)?|adher(?:e|es"
    r"|ing)"
    r"|meets?|aligned",
    re.IGNORECASE,
)
_SOLD_AS_SERVICE = {"CMMC", "HIPAA", "GDPR", "NIST 800-171", "PCI DSS", "SOC 1", "SOC 2", "FedRAMP"}
# Nobody certifies a company for these.
_TICKED_AS = {
    "ITAR": "registered",
    **dict.fromkeys(("HIPAA", "GDPR", "NIST 800-171", "PCI DSS"), "compliant"),
    **dict.fromkeys(("SOC 1", "SOC 2", "SOC 3"), "audited"),
}
_WORTH = "not_certified certified registered compliant audited stated pursuing mentions".split()
# SQF Level 2 and BRC Grade AA are results of an audit, so they need no word such as certified.
_GRADED = re.compile(
    r"\W*(?:(?:code|food safety|certification|certified|issue \d|edition \d(?:\.\d)?)\W+)*"
    r"(?:level|lvl)\.? ?(?:2|3|II|III|two|three)\b",
    re.IGNORECASE,
)
_GRADE = re.compile(
    r"\W*(?:grade|rated|rating)?\W*\b(?-i:A{1,2})\b\+?(?: ?(?:grade|rat\w+))?", re.IGNORECASE
)
_STANDARDS = [(s, re.compile(s["pattern"], re.IGNORECASE)) for s in _WORDS["standards"]]
_ANY_STANDARD = "|".join(s["pattern"] for s in _WORDS["standards"])
# Words that may stand between a standard and the word that says how it is met.
_LINKING = re.compile(
    rf"(?:{_ANY_STANDARD}|\((?!not|pending|exp)[A-Z][\w ]{{5,50}}\)|[\s,&/|()–:+-]|\b(?:and|or|both"
    r"|fully|level|type|rev|quality|management"
    r"|food|safety|standards?|systems?|requirements?|is|are|include[sd]?|the|our|facilit(?:y|ies)"
    r"|multi-?sites?|global(?:ly)?"
    r"|[ivx\d]+|ISO|IEC|assessment"
    r"|(?-i:(?!CERTIF|ACCRED|REGIST|COMPL|AUDIT|ATTEST|REPORT|EXAMIN|CONFORM"
    r"|MEET)[A-Z][A-Z\d]{1,8}))\b)*+",
    re.IGNORECASE,
)
_CLAUSE = re.compile(
    r"\s*;\s*|,?\s+(?:but|while|whereas|however)\s+|,?\s+and\s+(?=(?:we|are|is|currently|actively"
    r"|now|working|pursuing|in the process|our|hold|have|plan|also|will)\b)"
    r"|,\s+(?=(?:pursuing|working|currently|with)\b)",
    re.IGNORECASE,
)
_PURSUING = re.compile(
    r"\b(?:pursu\w+|working (?:toward|towards|on)|in (?:the )?process|in progress|seeking"
    r"|plan(?:s|ning)? to|preparing(?! [A-Za-z]+s for\b)|expects? (?:to|our)|expecting|on track"
    r"|will be|soon|goal|underway|pending)\b(?! \w+,)",
    re.IGNORECASE,
)
# SQF certification pending, SQF certified by 2090.
_COMING = re.compile(
    r"\W*(?:(?:certif\w+|accreditation|registration|compliance|audit|assessment|status|is|are"
    r"|currently|now|also|be)\W+)*(?:pending|coming|underway|scheduled|planned|expected|soon"
    r"|in (?:the )?(?:progress|process|works)"
    r"|(?P<by>by|in|for) (?:the end of |early |late |mid-?|\w+ )?(?P<year>20\d\d))\b",
    re.IGNORECASE,
)
_NOT_HELD = re.compile(
    r"\b(?:not(?! (?:all|every|many|most)\b)|no longer|never|formerly|previously|used to"
    r"|(?:was|were) once|expired|lapsed|without|non|lost|gave up|dropped|surrendered|ceased"
    r"|(?:we|they|company|firm) let)\b"
    r"(?! (?:only|just)\b)|n['’]t\b",
    re.IGNORECASE,
)
_LOST = re.compile(
    r"\W*(?:(?:is|was) )?not\b|[^.;]{0,40}\b(?:expired|lapsed?|withdrawn|suspended|revoked"
    r"|cancell?ed|discontinued|dropped|surrendered)\b",
    re.IGNORECASE,
)
_ABOUT_OTHERS = re.compile(
    r"\b(?:suppliers?|co-packers|co-manufacturers|growers|farms"
    r"|vendors?|partners?|subcontractors?|manufacturers|mills|data cent(?:er|re)s?"
    r"|host(?:ed|ing)|cloud|aws|azure|customers?|clients?|you|your|companies|businesses|help\w*"
    r"|consult\w*|software for|what is|how to|require[sd]?|training|work with)\b",
    re.IGNORECASE,
)
_THOSE = re.compile(
    r"\b(?:organi[sz]ations|contractors|firms|providers|businesses|those|anyone"
    r"|members|candidates?|applicants?|professionals?|an organi[sz]ation|a (?:company|person))\b",
    re.I,
)
# Get SOC 2 certified is a call to the reader.
_ASKS_YOU = re.compile(
    r"\W*(?:(?:don['\u2019]t|do not) (?:let|wait|risk)|(?:partner|work|team up|talk"
    r"|speak) (?:with|to)|contact|call"
    r"|let|trust|join|ask|schedule|download|learn|see how|find out|prepar(?:e|ing) for|need|ready"
    r"|navigat(?:e|ing)|understanding|achieving|simplify\w*|streamlin\w*|accelerat\w*)\b",
    re.IGNORECASE,
)
# In this article we discuss CMMC. Contractors must meet it.
_TALKS_ABOUT = re.compile(
    r"\b(?:discuss\w*|article|blog|explain\w*|explor(?:e|es|ing)|understand\w*|intricacies"
    r"|importance|OSCs?"
    r"|must|needs? to|needing to|required to|allowed to)\b",
    re.IGNORECASE,
)
# Maintaining CMMC compliance can help. It is a sentence about anybody.
_A_FULL_SENTENCE = re.compile(
    r"\b(?:can|is|are|have|has|should|must|will|may|when|provides?|requires?)\b", re.IGNORECASE
)
_A_PLANT_HOLDS = re.compile(
    r"\b(?:the|this) (?:[\w-]+ )?(?:facility|plant|bakery|factory|site|warehouse|shop|lab"
    r"|team)\b"
    r"|\b(?:all|both|each|every|\d+)(?: of)?(?: our| the| \d+| two| three| four| five)?"
    r" (?:[\w-]+ ){0,3}?(?:facilit(?:y|ies)|plants?|baker(?:y|ies)|factor(?:y|ies)|sites?"
    r"|warehouses?|locations?)\b",
    re.I,
)
_CALLS_TO = re.compile(
    r"\W*(?:protect|maintain(?:ing)?|achiev(?:e|ing)|meet(?:ing)?|get|stay|ensure|secure|keep"
    r"|pass|win|become)\b",
    re.IGNORECASE,
)
_CMMC_ROLE = re.compile(
    r"(?:CMMC)?(?:-AB|\W+(?:AB )?(?:RPO|Registered (?:Provider|Practitioner)|Accreditation Body"
    r"|Certified (?:Professional|Assessor)|Assessor|Third[- ]Party|C3PAO))",
    re.IGNORECASE,
)
# PCI DSS QSA is a firm that audits others.
_AUDITS_IT = re.compile(
    r"\W*(?:(?:approved|certified|accredited)\W+)*(?:QSA|ASV|qualified security assessor"
    r"|approved scanning)\b",
    re.IGNORECASE,
)
# We hold CMMC Level 1 and are in the process of obtaining Level 2.
_NEXT_LEVEL = re.compile(
    r"\b(?:in the process of|working (?:toward|towards|on)|pursuing|seeking)\b[^.;]{0,30}?"
    r"\blevel \d\b",
    re.IGNORECASE,
)
_SUPPORTS = re.compile(
    r"\b(?:help\w*|support\w*|offer\w*|solutions?|guid\w+|enabl\w+|ensur\w+|architect\w*|tailor\w*"
    r"|assist\w*|implement\w*|templates?|built to|builds?|deploy\w*|design\w*|deliver\w*"
    r"|provid\w+)\b",
    re.IGNORECASE,
)
# Work that a consultant sells. A gap assessment or a path to compliance is for a client.
_OFFER_VERB = re.compile(
    r"\b(?:we|you|experts?|team|consultants?|specialists?|services?)"
    r" (?:\w+ly |also |can |will |then )*"
    r"(?:conduct|perform|architect|ensure|design|build|deliver|offer|provide|guide|help|prepare"
    r"|assess|take|handle|simplify|focus|speciali[sz]e|assist|support|implement|align|map|walk"
    r"|bring|get|make)s?\b",
    re.IGNORECASE,
)
_OFFERS_IT = re.compile(
    rf"\bgap[- ](?:assess|analys)\w*|\bmock\b|\bsimulat\w+"
    r"|\b(?:templates?|checklists?|tool ?kits?|glossary|guides|e-?books?|white ?papers?)\b"
    r"|\bfail(?:ure|s|ing)? to\b|^\W*(?:explore|download|discover|learn)\b"
    r"|\b(?:readiness|remediation|road ?maps?|OSCs?)\b"
    r"|\b(?:path|journey|route|way) to (?:[\w-]+ ){0,4}?(?:complian|certif)\w+"
    rf"|\btailored (?:for|to)\b|{_OFFER_VERB.pattern}",
    re.IGNORECASE,
)
_MEETS_IT = re.compile(
    r"(?:['\u2019](?:re|m|ve)|\b(?:is|are|am|was|were|been|as|hold(?:s|ing)?|ha(?:s|ve)|maintain(?:s|ed)?"
    r"|achiev(?:es?|ed)|earn(?:s|ed)|receiv(?:es?|ed)|complet(?:es?|ed)|pass(?:es|ed)?|obtained"
    r"|remains?|became|meets?|comply|complies|follows?|undergo(?:es)?))\b[^.;,]{0,60}$",
    re.IGNORECASE,
)
_CERTIFIED_NEXT = re.compile(
    r"[^.;,]{0,30}\b(?:certified|accredited|compliant|audited|attested|certification)\b", re.I
)
_THEY = r"(?:organi[sz]ations?|contractors?|business(?:es)?|compan(?:y|ies)|suppliers?|firms?)"
_FOR_THEM = re.compile(
    r"\b(?:help(?:s|ed|ing)?|guid(?:es?|ing)|organi[sz]ations?|contractors?|businesses|clients?"
    r"|companies|customers?|your?)\b",
    re.IGNORECASE,
)
_USERS = re.compile(
    r"\b(?:compan(?:y|ies)|customers?|clients?|contractors?|suppliers?|organi[sz]ations?|firms?|teams?"
    r"|businesses|manufacturers?) (?:\w+ly |now |also |that |who )?(?:use|rely on|trust|cho(?:o|)se"
    r"|have (?:passed|achieved|earned|met))s?\b(?!(?: on| in)? our\b)",
    re.IGNORECASE,
)
_REACHED = re.compile(
    r"\b(?:achiev|earn|receiv|obtain|attain|reach|pass|complet)ed (?:our |the |full |official )?$",
    re.IGNORECASE,
)
_CASE_STUDY = re.compile(r"case-?stud|success-stor|testimonial|/blogs?/|/articles?/", re.IGNORECASE)
_NOT_THAT = re.compile(
    r"\W*(?:\([^)]*\)\W*)?(?:is|are)(?: not|n['\u2019]t) (?:an?|the|just|simply|merely|only|one"
    r"|about|new|enough|optional"
    r"|out|required|mandatory|something)\b",
    re.IGNORECASE,
)
_USED_BY = re.compile(
    r"\b(?:used|in use|chosen|hired|engaged|offered|provided|required|trusted) by (?:the )?$", re.I
)
# SQF certification means that a plant is audited. The line explains the certificate.
_EXPLAINS = re.compile(
    r"\W*(?:(?:certification|certificate|compliance|standard|audit|report|level \d)\W+)*"
    r"(?:means?|refers?|requires?|demonstrates?|proves?|is (?:an?|the)|are (?:an?|the)"
    r"|applies|has (?:\w+ )?changed|(?:is|are) (?:expected|required|mandatory))\b",
    re.IGNORECASE,
)
_AS_ONE = re.compile(r"\W*(?:as|being) (?:an?|the)\b", re.IGNORECASE)
_DO_IT = re.compile(r"\W*(?:get(?:ting)?|becom(?:e|ing)|earn|obtain|achieve|stay)\b", re.I)
_PLACE = (
    r"(?:plants?|facilit(?:y|ies)|shops?|baker(?:y|ies)|compan(?:y|ies)|firm|business|warehouses?"
    r"|kitchens?|lab\w*|factor(?:y|ies)|foundry|systems?|programs?|process\w*|sites?|buildings?"
    r"|locations?|operations?|lines?|manufactur\w+|organi[sz]ation|provider|contractor|center)"
)
# A certified person, course or supplier is no certificate of the company.
_CERTIFIED_PERSON = re.compile(
    r"\W*(?:[\w-]+ ){0,2}(?:staff|employees|personnel|practitioners?|auditors?|consultants?"
    r"|technicians?|professionals?|experts?|coordinators?|inspectors?|welders?|drivers?|assessors?"
    r"|implementers?|instructors?|analysts?|specialists?|engineers?|managers?|architects?"
    r"|officers?|person|people|chefs?|cooks?|bakers?|machinists?|operators?|owners?|founders?"
    r"|president|leaders?|leadership|training|trainers?|courses?|classes"
    r"|provider organi[sz]ations?)\b",
    re.IGNORECASE,
)
# Our payment processor is certified, and our HIPAA compliance software is for sale.
_OUR_OTHERS = re.compile(
    r" (?:sister|parent|holding) |"
    r" (?:[\w-]+ ){0,3}(?:processors?|providers?|hosts?|gateways?|platers?|treaters?"
    r"|contractors?)\b",
    re.IGNORECASE,
)
_FOR_SALE = re.compile(
    r"\W*(?:[\w-]+ ){0,2}(?:services?|software|solutions?|tools?|tooling|platforms?|consult\w*"
    r"|automation|frameworks?|packages?|products?|templates?|checklists?|kits?|apps?|readiness)\b",
    re.IGNORECASE,
)
# Words before a standard that leave no doubt that the line is about the company.
_GOODS = re.compile(
    r"\W*(?:[\w-]+ ){0,2}(?:ingredients|materials|parts|foods?|goods|components|meats?|produce"
    r"|suppliers?)\b",
    re.IGNORECASE,
)
_BARE = re.compile(
    rf"(?:{_ANY_STANDARD}|\W|\b(?:an?|the|this|entire|all|own|fully|now|also|currently|proudly"
    rf"|both|and|or|is|are|has|been|as|to|by|for|since|family|veteran|wom[ae]n|minority|locally"
    rf"|owned|operated|{_CERTIFIED}|registered|compliant|quality"
    rf"|management|main|new|{_PLACE}|hold\w*|maintain\w*|(?:19|20)?\d\d)\b)*+",
    re.IGNORECASE,
)
_ANY_FIRM = re.compile(
    r"\W*(?:an?|any|every) (?:[\w-]+ ){0,2}(?:company|firm|business|employer|manufacturer|carrier"
    r"|contractor|agency)\b",
    re.IGNORECASE,
)
_ANY_ONE = re.compile(r"\W*(?:an?|any|every|each|most)\b", re.IGNORECASE)
_SAYS_MORE = re.compile(
    r"\b(?:must|should|can|will|may|might|means?|helps?|has|have|is|are|keeps?|offers?|needs?"
    r"|ensures?|gives?|makes?|shows?)\b",
    re.IGNORECASE,
)
# Verbs for a certificate that the company has itself. We buy from certified mills has none.
_HAS_IT = re.compile(
    r"['’](?:ve|re|m)\b|\b(?:have|has|are|is|am|was|were|been|be|hold\w*|maintain\w*|achiev\w+"
    r"|earned|receiv\w+|awarded|obtain\w+|gained|pass\w*|complet\w+|bec[ao]m\w+|remain\w*|keeps?"
    r"|got|includ(?:e|es|ed)|operat\w+|runs?|owns?|meets?|compl(?:y|ies)|conform\w*|adher\w+"
    r"|follow\w*|undergo\w*"
    r"|renew\w*|carr(?:y|ies)|boasts?)\b",
    re.IGNORECASE,
)
_IS_IT = re.compile(r"['’](?:re|m)\b|\b(?:are|is|am|was|were|been|be|bec[ao]m\w+|remain\w*|as)\b")
_ELSEWHERE = re.compile(
    r"\b(?:comes?|bought|buy|sourced?|made|produced|manufactured|stored?|hosted|processed|packed"
    r"|sold|sell|suppl\w+|provided?|delivered|work\w*|partner\w*|serv\w+|use[sd]?)\b.{0,40}"
    r"\b(?:by|in|from|at|for|with|through|to)\b|\b(?:for|by|from|through)\W*(?:(?:an?|the|all) )?$",
    re.IGNORECASE,
)
_NO_SUBJECT = re.compile(
    r"\W*(?:(?:and|also|currently|now|actively|proudly)\W+)*(?:are|is|hold|have|has|holds"
    r"|maintains?)\b",
    re.IGNORECASE,
)
# Globex is certified names another company. The plant is certified does not.
_SOMEBODY = re.compile(
    rf"(?:^|\s)(?!(?:it|this|that|which|everything|{_PLACE})\b)[\w'’&.-]+ (?:\w+ly |also |now )*"
    r"(?:is|was|has|holds|maintains|achieved|earned|received|became)\b",
    re.IGNORECASE,
)
_HOLDS = re.compile(
    r"\b(?:our|we|hold\w*|have|has|achieve[sd]?|maintain\w*|earn(?:s|ed)|receive[sd]?|awarded"
    r"|complete[sd]|obtain(?:s|ed)|gain(?:s|ed)|attain(?:s|ed))\b",
    re.IGNORECASE,
)
_CERTIFICATE_NO = re.compile(
    r"\bcert(?:ificate|ification)?\.? ?(?:no\.?|number|#)[:# ]*([A-Z0-9][A-Z0-9-]{3,29})\b",
    re.IGNORECASE,
)
_ANY = re.compile(_ANY_STANDARD, re.IGNORECASE)
# Certified by a named body to a standard.
_LEAD = re.compile(
    r"\s*(?:(?:by|with) (?:the )?[A-Z][\w&.-]*(?: [A-Z][\w&.-]*){0,3} (?=to |for |under )"
    r"|(?i:as (?:meeting|conforming (?:to|with)|compliant with|being)"
    r"|(?:all )?(?:the )?requirements? of"
    r"|to|for|under|in|with|by|the|our|is)(?!\w)\s*|:\s*)*"
)
_OWNED_STATE = re.compile(rf"(?:{_ANY_STANDARD})\W*(?:\w+ ){{0,2}}$", re.IGNORECASE)
_BARE_OWNER = re.compile(
    rf"(?:['’]s)?(?:{_ANY_STANDARD}|\W|\b(?:an?|the|own|fully|now|both|and|or|{_PLACE}|new|quality"
    r"|main|entire|latest|current|most|recent|annual|[\d,]+|square|sq|foot|feet|ft|modern|large"
    r"|\w+-\w+)\b)*+",
    re.IGNORECASE,
)
_WORD = r"(?:[A-Z][\w&.'\u2019\u00ae-]*|[a-z]+[A-Z]\w*)"
_NAME = rf"{_WORD}(?: (?:(?:of|and|for|&) (?:the )?)?{_WORD}){{0,7}}"
_COPYRIGHT = re.compile(
    r"(?:\u00a9|\(c\)|[Cc]opyright)(?:\W|[Cc]opyright|\d{4}|by |[Tt]he )*"
    rf"(?P<name>(?!All\b){_NAME})"
)
# Founded in 1985, Globex is a carrier. Globex is a carrier founded in 1985.
_NAME_NEXT = re.compile(rf",? (?:[Tt]he )?(?P<name>{_NAME})(?: \([^)]*\))?,? [a-z]")
_NAME_FIRST = re.compile(rf"(?:The )?(?P<name>{_NAME})(?: \([^)]*\))?(?:,? (?:is|was)|, founded) ")
# We bought Globex, founded in 1985.
_NAME_BEFORE = re.compile(
    rf"[a-z,] (?P<name>{_NAME})(?:,| was| were|, which was| is) founded\b[^.;]{{0,12}}$"
)
_NO_NAME = re.compile(
    rf"(?:The )?(?i:{_FIRM})\b"
    r"|(?:We|Our|It|Its|He|She|They|This|That|These|There|What|Today|Now|In|As|With|From|My)\b"
)
_REGION = (
    r"(?:in|across|throughout|within|around|covering|serving) (?:(?:the|all of|greater|metro"
    r"|downtown|north|south|east|west|northern|southern|eastern|western|central) )*"
    r"(?-i:(?!(?:The|Our|Your|All)\b)[A-Z])[\w.'\u2019-]*"
)
_IN_REGION = re.compile(rf"\b{_REGION}", re.IGNORECASE)
_WHOLE_REGION = re.compile(
    r"(?:United States|U\.?S\.?A?|America|North America|Canada|Europe|Australia|UK|nation)\b"
)
_OF_REGION = "The number is for one region, and another line of the site gives a larger number."
_OF_REGIONS = "The number is for one region, and the pages read give none for the whole company."
_OF_BRANCH = "The number is for one office, shop or other site and not for the whole company."
_WITH_OTHERS = "The number counts a parent or sister company too and not this company alone."
_TOGETHER = re.compile(
    r"(?:\b(?:together|combined|along|jointly) with (?:our|its|the) (?:[\w-]+ ){0,2}?"
    r"(?:parents?|sisters?|affiliates?|affiliated)\b(?:,? (?!(?:we|our|and)\b)[\w&.'\u2019-]+){0,5}"
    r"|^\W*with (?:our|its) (?:parent|sister|affiliated?)s?(?: (?:company|companies|firms?))?"
    r"(?: (?-i:[A-Z])[\w&.'\u2019-]*)*),? "
    r"(?:we|(?:our|the) (?:group|family))(?: (?:now|also|currently|\w+ly))* [a-z]+"
    r"(?:(?!\b(?:our|we|and)\b)[^.;,])*$",
    re.IGNORECASE,
)
_OF_BRAND = (
    "The site belongs to an office of a brand or to the brand, and the number counts all its "
    "offices."
)
_CUSTOMER_SAYS = "A customer seems to speak about homes that the company looks after for him."
# Property managers assigned to our five homes. The company would not speak so of itself.
_CARED_FOR = re.compile(
    r"\b(?:assigned to|manag(?:es|ed|ing)|manager (?:of|for)|handl(?:es|ed|ing)|looks? after"
    r"|look(?:ed|ing) after|tak(?:es|en|ing) care of|car(?:es|ed|ing) for|rent(?:s|ed) out)"
    r"(?: all(?: of)?)? our\W*$",
    re.IGNORECASE,
)
# Each office is independently owned and operated.
_FRANCHISE = re.compile(
    r"\bindependently[- ]owned (?:and|&) (?:independently[- ])?operated\b"
    r"|\b(?:local franchise|franchised? (?:owner|location|office)s?)\b",
    re.IGNORECASE,
)
_BRAND_WIDE = re.compile(
    r"\b(?:nationwide|worldwide|coast[- ]to[- ]coast|franchis\w+"
    r"|(?:across|throughout|in) (?:the )?(?:country|nation|world|globe|U\.?S|United States|America"
    r"|North America|\d+ (?:states|countries)))\b"
    r"|\b\d[\d,]* ?(?:\+|plus)? (?:[\w-]+ ){0,2}(?:offices|locations|franchises)\b",
    re.IGNORECASE,
)
# The hotel renovated all 463 rooms.
_ALL_OF_THEM = re.compile(r"\ball(?: of)?(?: (?:our|the|its))?\W*$", re.IGNORECASE)
# Before he joined us he bought a route of 100 pools.
_EARLIER_WORK = re.compile(
    r"\b(?:before|prior to) (?:\w+ ){0,3}\w+ing\b"
    r"|\b(?:began|started)(?: \w+)? by (?:buying|purchas\w+|acquiring)\b"
    r"|\b(?:sold|bought|purchased) (?:his|her|a|an|the)\b",
    re.IGNORECASE,
)
_ONE = re.compile(r"\W*(?:one|1)\b", re.IGNORECASE)
_A_YEAR = re.compile(r"(?:19|20)\d\d[ :\u2013-]*")
_PART_OF_HOME = "The sentence describes one place to stay."
_TYPES = "The page names {} types of aircraft. It does not say how many of each there are."
_SEARCH_TOTAL = (
    "The number is the total that the site's own search shows on the page that lists its homes. "
    "The company does not say in words how many it manages."
)
_LINE_OF_LIST = "It stands in a list of machines and counts one line of it."
_PART_OF_LIST = "The page lists only a part of the homes, such as those of one kind or place."
_FREE_NOW = re.compile(r"(?:available|vacant|unoccupied|open|listed|advertised)\b", re.IGNORECASE)
_TO_LET_NOW = (
    "It is a count of search results. On a site that lets by the month these are the homes that "
    "are free now, not all that the company manages."
)
_OFFERED_WORK = (
    "The sentence offers work on it to clients and does not say that the company meets it."
)
_LISTED = "The page lists several of them one by one, so this counts one of them."
_SMALLER = "Another line of the site says how many it has under management now."
_PART = "The number is for a part of the staff."
_A_PART = "The sentence says that these are a part of a larger number."
_FORMER = "The sentence tells what a person did, and the number can be for an earlier employer."
_SEVERAL = "The page introduces several companies."
_OTHER_YEAR = "The site gives another year for its start in more places."
_NAMES_OTHER = "The sentence names another company than the site."
_NOT_THE_FIRM = "The sentence is about something other than the company itself."
_OWNED_SINCE = "It is the year since which the owners have had it, and it can be older."
_FOR_YEARS = "It says how long the company has done this work, and the company can be older."
_NOT_ITS_OWN = "The sentence does not say that the company itself holds it."
_OTHER_NAME = "The page data gives this for another name than the one of the site."
_NOT_OURS = "The sentence is about customers, suppliers, an offer or something else."
_UNCLEAR = "The sentence does not say whose number this is."
_HOMES = re.compile(
    r"\b(?:apartment|rental|home|house|cond(?:o|ominium)|cabin|cottage|chalet|villa|townho(?:m|us)e"
    r"|residential|(?:multi|single)[- ]?family)",
    re.IGNORECASE,
)
_WHAT_KIND = "The sentence does not say whether these are homes."


def _number(text: str, scale: str | None = None) -> float:
    scaled = _TIMES.get((scale or "").strip().lower(), 1)
    if not text[0].isdigit():
        total = part = 0
        for word in re.split(r"[ ,-]+", text.lower()):
            if word in ("hundred", "dozen"):
                part *= _TIMES[word]
            elif word == "thousand":
                total, part = part * 1000, 0
            else:
                part += _VALUE.get(word, 0)
        return (total + part) * scaled
    plain = re.sub(r"[,\u00a0\u2009\u202f]", "", text)
    if scaled == 1 and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", plain):
        plain = plain.replace(".", "")  # 1.200 employees are never one and a fifth
    return float(plain) * scaled


def _amount(found: re.Match[str]) -> tuple[int | None, int | None, str] | None:
    """Low, high and how the page bounds them, or None if it is no usable count."""
    word = (found["word"] or "").lower()
    between = word == "between"
    if (found["between"] or "").lower() == "and" and not between:
        return None
    low = _number(found["low"], found["scale"])
    high = _number(found["high"], found["scale"]) if found["high"] else None
    bare = re.fullmatch(r"(?:19|20)\d\d", found["low"]) and not (found["plus"] or word)
    if low <= 0 or low != int(low) or bare or (high is not None and high < low):
        return None
    if high is not None:
        return int(low), None if found["plus2"] else int(high), "range"
    mark = (found["mark"] or "")[:1]
    if found["plus"] or mark in (">", "\u2265") or re.fullmatch(_MORE, word):
        return int(low), None, "at least"
    if found["minus"] or mark or (word and re.fullmatch(_LESS, word)):
        return None, int(low), "at most or nearly"
    return int(low), int(low), "about" if word else "exact"


# How the page compares its number. bound puts over and at least into one word, and this does not.
_COMPARISONS = {
    "more than": _OVER,
    "at least": _FLOOR,
    "nearly": _NEARLY,
    "less than": _UNDER,
    "at most": _CEILING,
}
_COMPARED = {"at most or nearly": "at most"} | {
    b: b for b in ("exact", "about", "at least", "range")
}


_MARKS = {">": "more than", "<": "less than", "\u2265": "at least", "\u2264": "at most"}
_MARKS |= {">=": "at least", "<=": "at most"}


def _comparison(found: re.Match[str], bound: str) -> str | None:
    """more than for over 20, at least for 20+ and at most for up to 20."""
    word = (found["word"] or "").lower()
    if bound == "range":
        return "at least" if found["plus2"] else "range"
    if found["mark"]:
        return _MARKS[found["mark"].strip()]
    words = (name for name, pattern in _COMPARISONS.items() if word and re.fullmatch(pattern, word))
    return next(words, _COMPARED.get(bound))


# We have 20 trucks or more. The bound stands behind the thing.
_BOUND_BEHIND = re.compile(
    r" (?:or (?:(?P<more>more|over|above)|(?P<less>fewer|less|under)|so)|(?P<up>(?:and|or) up))\b"
    r"(?=\W*$|[.,;:)]| (?:in|on|at|across|throughout|for|to|and|under|today|now)\b)",
    re.IGNORECASE,
)


# As of March 2026, we run 8 shops.
_MONTHS_OF_A_YEAR = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DATE = (
    r"(?:(?:the end of |year[- ]end )?(?:"
    rf"(?:(?P<first>\d{{1,2}})(?:st|nd|rd|th)? (?:of )?)?(?P<month>{_MONTH})"
    r"(?: (?P<day>\d{1,2})(?:st|nd|rd|th)?)?,? (?P<year>(?:19|20)\d\d)"
    r"|(?P<number>\d{1,2})/(?P<date>\d{1,2})/(?P<then>(?:19|20)\d\d)|(?P<only>(?:19|20)\d\d))\b)"
)
_AS_OF = re.compile(rf"\bas of {_DATE}", re.IGNORECASE)
# We employ 45 people worldwide as of March 2026. The words between may only name a place.
_DATED_BEHIND = re.compile(
    r"(?: (?:worldwide|nationwide|in total|(?:in|across|throughout) "
    r"(?-i:[A-Z])[\w.-]*(?: (?-i:[A-Z])[\w.-]*)*))?"
    rf" (?P<open>\()?as of {_DATE}(?=\W*$|[.,;:)]| (?:and|but)\b)",
    re.IGNORECASE,
)


# Whether the company owns, manages or leases what it counts. An owned home is no managed one.
_RELATIONS = {
    "owned": r"own(?:s|ed)?",
    "managed": r"manag(?:e|es|ed|ing)|under (?:our )?management|overs(?:ee|ees|aw|een|eeing)"
    r"|look(?:s|ed|ing)? after|car(?:e|es|ed|ing) for",
    "leased": r"leas(?:e|es|ed|ing)",
}
_DEED = (
    rf"(?:{'|'.join(_RELATIONS.values())}|operat(?:e|es|ed|ing)|r[au]n(?:s|ning)?"
    r"|maintain(?:s|ed|ing)?)"
)
_JOIN = r"(?:,? (?:and|or|&|and/or) |, | ?/ ?)"
_ADVERB = (
    r"(?:also|now|still|today|both|together|proudly|have|has|do|does"
    r"|(?!(?:part|partial|joint|fami|supp|local|private|independent|cooperative|most|main|large"
    r"|primari|near|virtual|practical|effective)ly\b)\w+ly)"
)
_GATHERED = r"(?:fleet|portfolio|collection|total|network|group|mix|chain|team|staff)"
# What may stand between a verb and its number. We own our yard and run 28 trucks has more.
_UP_TO_IT = (
    rf"(?: (?:(?:an?|the|our|its) (?:[\w-]+ ){{0,4}}?{_GATHERED} (?:of|with|totaling)|all of"
    rf"|{_MORE}|{_LESS}|{_ABOUT}|between|from|well|just|only|now|an?|the|our|its|all|these|another"
    r"|exactly|new|modern|large|single|\w+ly))*[ (>=<\u2264\u2265]*$"
)
# From a verb to its number. We own nearly all of our 28 trucks has a word too many.
_STRAIGHT = (
    rf"(?: (?:an?|the|our|its) (?:[\w-]+ ){{0,4}}?{_GATHERED} (?:of|with|totaling))?"
    r"(?: all(?: of)?)?(?: (?:the|our|its|these))?(?: (?:just|only|exactly|an?))?"
    rf"(?: (?:{_MORE}|{_LESS}|{_ABOUT}|between))?"
    r"[ (>=<\u2264\u2265]*$"
)
# Company-owned, and owned and leased. Owned and rented is a kind that the pattern leaves out.
_HELD = r"(?:owned|leased|managed|operated|maintained)"
_WAYS = rf"(?P<how>(?>{_HELD}(?:{_JOIN}(?:company[ -])?{_HELD})*))\b"
_HELD_INSIDE = re.compile(
    rf"(?:^(?:new |modern |additional )?|\b(?:company|corporate|wholly|fully)[ -]){_WAYS}"
    rf"(?!,|/| (?:and|or|&|plus|as)\b)|(?: under management| managed)$|^professionally managed\b",
    re.IGNORECASE,
)
_ALL_HELD = re.compile(
    rf"(?: are|, all)(?: all| now| fully)*(?: company[ -]| corporate[ -]| ){_WAYS}(?: by us)?\W*$",
    re.IGNORECASE,
)
# One word of these besides the verb itself, and nobody can say that all are owned or leased.
_HOLDING = re.compile(
    r"\b(?:(?:co-?)?own(?:s|ed|ing|er\w*)?|leas(?:e[sd]?|ing)|rent(?:s|ed|ing)?|financ\w+|franchis\w+"
    r"|belong\w*|partner\w*|affiliat\w+|investors?|lenders?|joint\w*|venture|together|stakes?"
    r"|shares?|interest|half|majority|most\w*|some|many|part(?:ly|s|ial\w*)?|with|through"
    r"|of (?:them|these|those|which)|including|not|none|never|by (?!us\b))\b|n['\u2019]t\b|%",
    re.IGNORECASE,
)
# We own 4 trucks and lease 26 trucks says how each number is held.
_HOLD = "|".join(_RELATIONS.values())
_COUNTED = (
    r"\d[\d,]*\+? (?!(?:of|to|out|from|for|with|are|is|and)\b)[a-z-]+"
    rf"(?: (?!(?:{_HOLD})\b)[a-z-]+){{0,2}}?"
)
_THEN_HOLDS = re.compile(rf",? and (?:we )?(?:{_HOLD}) {_COUNTED}", re.IGNORECASE)
_HOLDS_FIRST = re.compile(
    # We own and manage 300 homes and manage 900 homes does not say that all 900 are owned.
    rf"(?P<kept>^\W*(?:(?!(?:and|or|operat\w+|r[au]n\w*|maintain\w*|{_HOLD})\b)[\w-]+ ){{1,3}})"
    rf"(?:{_HOLD}) {_COUNTED},? and (?:we )?"
    rf"(?=(?:{_HOLD}){_STRAIGHT})",
    re.IGNORECASE,
)
_PLAIN_END = re.compile(
    r"\W*$|,? (?:and|in|across|throughout|around|from|today|outright|nationwide|as of)\b",
    re.IGNORECASE,
)


_OF_OTHERS = r"(?:sister|parent|holding|affiliated?|client|partner|subsidiary|franchis\w+)"
_SITE_KIND = (
    r"(?:offices?|branch(?:es)?|divisions?|regions?|campus(?:es)?|locations?|shops?|stores?"
    r"|facilit(?:y|ies)|plants?|warehouses?|terminals?|depots?|yards?|garages?|clinics?"
    r"|communit(?:y|ies))"
)
_HAS_THEM = (
    r"(?:has|have|had|employs?|manages?|runs?|operates?|owns?|leases?|houses?|keeps?|includes?"
    r"|holds?|maintains?|features?|offers?|boasts?|looks? after|cares? for|oversees?|is home to"
    r"|contains?|uses?|staffs?)"
)


def _day(given: re.Match[str]) -> str:
    """A written day, month or year as 2026-03-31 or a part of it."""
    if given["only"]:
        return given["only"]
    year = given["year"] or given["then"]
    if given["number"]:
        month, day = int(given["number"]), int(given["date"])
        if month <= 12 and day <= 12 and month != day:
            return year  # 3/4/2026 is in March or in April
        month, day = (day, month) if month > 12 else (month, day)
    else:
        month = _MONTHS_OF_A_YEAR.index(given["month"][:3].lower()) + 1
        day = int(given["first"] or given["day"] or 0)
    try:
        return datetime(int(year), month, day or 1).strftime("%Y-%m-%d" if day else "%Y-%m")
    except ValueError:
        return year


def _relation_of(how: str, topic: str) -> str | None:
    """The relations that some verbs name. Own or run leaves it open."""
    held = [name for name, words in _RELATIONS.items() if re.search(rf"\b(?:{words})\b", how, re.I)]
    either = re.search(r"\bor\b|/", how)
    if either and re.search(r"\b(?:operat|r[au]n|maintain)", how, re.IGNORECASE):
        return None
    if topic == "units_managed" and "leased" in held:
        if either:
            return None
        held.remove("leased")  # A manager that leases homes lets them to tenants.
    return (" or " if either else " and ").join(held) if 0 < len(held) < 3 else None


# Our Dayton office manages 220 homes. The number is not one for the whole company.
_CAPITALS = rf"(?!(?:{_MONTH}|We|Our|The)\b)[A-Z][\w.'\u2019-]*"
_SITE = (
    rf"(?:(?:{_CAPITALS},? (?:(?:and|&) )?){{1,4}}(?i:{_SITE_KIND})"
    rf"|(?i:{_SITE_KIND}) in {_CAPITALS}(?: {_CAPITALS}){{0,2}})\b"
)
# Our Dayton team is the one of a place, and our Leasing team is not.
_SITE_TEAM = rf"(?!{_MONTH}\b)[A-Z][a-z]+(?: [A-Z][a-z]+)? (?:team|crew|staff)\b"
_ONE_SITE = re.compile(
    rf"\b(?i:our|the|its) (?:[a-z][\w-]* ){{0,2}}?(?P<scope>{_SITE}|{_SITE_TEAM})"
    rf"(?i:(?: (?:alone|now|currently|also|\w+ly))* {_HAS_THEM}{_UP_TO_IT})"
)
_AT_SITE = re.compile(
    r"(?: (?:are |is )?(?:(?:report|reports|reporting|assigned)(?: \w+ly)? to"
    r"|(?:(?:based|located|stationed|working|running|works?|operates?)(?: \w+ly)? )?"
    r"(?:at|in|(?P<out>from|out of))))"
    rf" (?:our|the) (?:[a-z][\w-]* ){{0,2}}?(?P<scope>{_SITE})"
)
_ALL_OVER = r"(?:in|across|throughout|around) (?:the )?"
_PLACE_NAME = rf"{_CAPITALS}(?:(?:,? (?:and |& )?| ){_CAPITALS})*"
# Winter Park and Three Rivers are towns. Winter Storage and Three States are none.
_NOT_IN_A_NAME = (
    r"(?!(?:States|Countries|Cities|Counties|Regions|Markets|Provinces|Continents|Major|Different"
    r"|Storage|Service|Season|Use)\b)"
)
# Words with a capital that are no place, as in 120 Employees in Total.
_NO_PLACE = (
    rf"(?!(?:(?:Spring|Summer|Fall|Autumn|Winter|(?i:{_SPELLED}))\b(?!,? {_NOT_IN_A_NAME}[A-Z])"
    r"|(?:Q\d|Addition|Total|Fact|House|Stock|Business|All"
    r"|This|These|Each|Every|Any|Your|My|Their|Its|One|Over|More|Many|Multiple|Several|Various"
    r"|Class|Real Estate|Use|Action|Motion|Transit|Storage|Reserve|Rotation|Person|Need"
    r"|Operation|Production|Service(?! (?:and|&))|(?:Active|Daily|Full|Regular) (?:Service|Use)"
    r"|(?:Good|Great|Excellent|Top|Perfect|Mint|Prime|Working|Running|Full)"
    r" (?:Condition|Shape|Order|Repair|Operation|Swing|Standing)"
    r"|(?i:(?:the )?(?:nation|country|world|globe|industry)))\b)"
    r")"
)
_AT_PLACE = re.compile(
    rf"\W*(?:(?:based|located|stationed) )?(?P<scope>{_ALL_OVER}{_NO_PLACE}{_PLACE_NAME})"
)
_IN_PLACE_WE = re.compile(
    rf"\W*(?:(?i:at|in) (?i:our|the) (?:[a-z][\w-]* ){{0,2}}?(?P<site>{_SITE})"
    rf"|(?P<scope>(?i:in|across|throughout) {_NO_PLACE}{_PLACE_NAME})),? "
)
# Each of our 6 shops has 8 bays, and 8 bays per shop.
_AT_EACH = re.compile(
    r"(?:^|[.;:,]|\band)\W*(?:each|every)\b(?! (?:(?:single|other|new) )?(?:days?|week|month|year"
    r"|morning|evening|night|hour|time|season|quarter|spring|summer|fall|autumn|winter|harvest"
    rf"|holiday|weekday|weekend|\w+day|{_MONTH})\b)[^.;,]*\b{_HAS_THEM}{_UP_TO_IT}",
    re.IGNORECASE,
)
# Every driver is certified and we have 28 trucks. The number is not the one of each driver.
_NEW_SPEAKER = re.compile(
    r"\b(?:and|but|or|because|as|so|since|while|when|for|that)(?: \w+ly| now| today)?\W*$",
    re.IGNORECASE,
)
# Each of the 22 stores we run employs 30 people. The number is still the one of each store.
_WE_RUN_HAS = re.compile(rf"we(?: {_ADVERB})* (?:{_DEED}|serve) {_HAS_THEM}\b", re.IGNORECASE)
_PART_OF_IT = re.compile(
    r"\b(?:of|in|at|for|with|to|from|by|on|near|across|within|under|each|every)\W*$", re.IGNORECASE
)
_FOR_EACH = re.compile(
    r"\W*(?:each(?=\W*$|[.,;])"
    r"|(?:per|(?:at|in|for) (?:each|every(?: one)?)(?: of (?:our|the|its))?)"
    rf" (?:[\w-]+ ){{0,2}}?{_SITE_KIND}\b)",
    re.IGNORECASE,
)
# The franchise has 510 locations, and our group owns 11 of them.
_SOME_OF_THEM = re.compile(
    rf"\b(?:we|our [\w-]+|the [\w-]+)(?: {_ADVERB})* {_HAS_THEM}\b[^.;]{{0,30}}"
    r"(?<!\ball)(?<!\beach) of (?:them|these|those|which)\b",
    re.IGNORECASE,
)
# We manage community associations representing 12,000 homes.
_IN_ASSOCIATIONS = re.compile(
    r"\b(?:associations|HOAs|POAs)\b[^.;,\d]{0,20}\b(?:represent\w*|compris\w+|serv(?:e|ing)"
    r"|cover\w*|contain\w*|with|of|total\w*|made up of|home to)(?: \w+){0,2}\W*$",
    re.IGNORECASE,
)
_OF_ASSOCIATIONS = "The company manages associations, and the number counts the homes in them."
_ONE_OF_MANY = "It is the number at each of several sites and not the total."
# What links a company to another one, which then has its own number. A shop run by a small
# company and a job with a part of a company speak of the company itself.
_OWNER_LINK = (
    r"(?:(?:owned|acquired|bought|controlled) by|belongs? to|(?:(?<!\bbe )(?<!become )part"
    r"|divisions?|subsidiar(?:y|ies)|units?|members?|franchis(?:es?|ees?)|licensees?) of)"
)
_ANY_LINK = (
    rf"(?:{_OWNER_LINK}|(?:backed|run|operated) by|affiliated with"
    r"|(?:affiliates?|dealers?|agents?) (?:of|for))"
)
_A_FIRM = r"(?:compan(?:y|ies)|firm|group|brand|chain|network|organi[sz]ation|corporation|carrier)"
_OF_OUR_OWN = re.compile(r"[^.;,]{0,30}\bof (?:our|its) own\b", re.IGNORECASE)
# Our parent, Globex Freight, has 640 trucks. Our parent portal is no company.
_KIN_FIRM = (
    r"(?:(?:parent|sister|affiliated|holding) (?:compan(?:y|ies)|firms?|organi[sz]ations?"
    r"|corporations?|groups?|brands?|business(?:es)?|entit(?:y|ies))|affiliates?|subsidiar(?:y|ies)"
    r"|parent|sister(?: (?!and\b)[a-z-]+)?|(?:parent|affiliated) [a-z-]+(?=,? \(?(?-i:[A-Z]))"
    r"|franchisees?|franchisors?|franchise (?:owners?|partners?)|dealers?|(?:sub-?)?contractors?"
    r"|lenders?|landlords?|partner (?:companies|firms)"
    # The members of a gym have 14 locations to choose from, and those are the gym's.
    r"|(?<!family )(?<!board )(?<!faculty )(?<!founding )(?<!cast )(?<!union )"
    r"members(?= (?:\w+ly )?(?:operate|own|run|employ|manage)\b))"
)
_VERB = rf"(?:{_HAS_THEM}|had|occup(?:y|ies)|serves?|served|is|are|was|were)"
_OTHERS_OWN = re.compile(
    r"\W*(?:(?:that|which|are|is|all|each) )*(?:owned by|belong(?:s|ing)? to)"
    r" (?:(?:our|the|its|their|independent|individual|local|other|private|third[- ]party) )*"
    r"(?:drivers|owner[- ]operators|(?:sub-?)?contractors|operators|franchisees|dealers|members"
    r"|partners|clients|customers|investors|lenders?|lessors?|banks?|third part(?:y|ies)|others"
    r"|leasing compan(?:y|ies))\b",
    re.IGNORECASE,
)

_TO_USE = frozenset({"aircraft", "courts", "units_managed", "service_bays", "guest_rooms"})
_SITES = frozenset({"locations", "hotels_managed", "units_managed", "guest_rooms"})
_NOT_HELD_THINGS = frozenset({"employees", "technicians", "customers_served"})
_NOT_A_NAME = re.compile(
    r"(?:the|of|and|for|city|county|new|north|south|east|west|york|jersey|mexico|carolina|dakota"
    r"|virginia|hampshire|angeles|francisco|diego|antonio|vegas|lake|valley|beach|bay|coast|island"
    r"|company|inc|llc|home|welcome)",
    re.IGNORECASE,
)


def _short_names(named: list[str], pages: list[_Page]) -> list[str]:
    """Factory Motor Parts (FMP) is FMP later on, and BCD Tofu House is BCD or BCD Tofu."""
    found: list[str] = []
    for name in dict.fromkeys(n.strip() for n in named if len(n) > 5):
        words = name.split()
        if len(words) < 2 or len(words) > 8:
            continue
        if re.fullmatch(r"[A-Z]{3,6}", words[0]) and not name.isupper():
            found.append(words[0])
        if len(words) > 2 and not any(_NOT_A_NAME.fullmatch(w.strip(",.")) for w in words[:2]):
            found.append(" ".join(words[:2]).rstrip(",."))
        first = "".join(
            w[0] for w in words if w[0].isupper() and w.lower() not in ("inc", "llc", "co")
        )
        if len(first) > 2 and any(re.search(rf"\b{first}\b", page.text) for page in pages):
            found.append(first)
        told = re.compile(
            rf"{re.escape(name)}(?:,? \w+\.?)? \((?P<short>[A-Z][A-Z&]{{1,7}})\)", re.I
        )
        for page in pages:
            if match := told.search(page.text):
                if match["short"].isupper():
                    found.append(match["short"])
    return found


_AND_SPACED = r"[\s&'’.,-]*".join("and")
_A_PART_OF_IT = re.compile(
    r"stores?|shop|locations?|corporate|careers?|about|info|home|www?\d?|go|web|us|en|new",
    re.IGNORECASE,
)
_LEGAL = re.compile(r"(?:inc|llc|corp|corporation|company|co|ltd|limited)$", re.IGNORECASE)


# Words that only say what kind of company it is. Acme Management speaks on acmecompanies.com.
_KIN = (
    r"(?:companies|company|group|management|mgmt|mgt|properties|property|realty|real ?estate"
    r"|rentals?|residential|communities|homes|enterprises|holdings|hospitality|partners|services"
    r"|vacations?|lodging|inc|llc)"
)
_KIN_LABEL = re.compile(rf"{_KIN}+", re.IGNORECASE)
_KIN_NAME = re.compile(rf"\W*{_KIN}(?:\W+{_KIN})*", re.IGNORECASE)


def _names_like(label: str, pages: list[_Page]) -> list[str]:
    """Names in the text that a domain shortens, as birchwoodmgt does Birchwood Management."""
    found: Counter[str] = Counter()
    for page in pages:
        for match in (m for said in page.said for m in re.finditer(_NAME, said.quote)):
            words = match[0].split()
            first = _same_words(words[0])
            if len(first) < 4 or not label.startswith(first):
                continue
            rest = label[len(first) :]
            if _KIN_LABEL.fullmatch(rest) and (kin := _KIN_NAME.match(match[0], len(words[0]))):
                found[match[0][: kin.end()].rstrip(" .,")] += 1
                continue
            if len(first) < 5:
                continue
            if len(words) == 1:
                if re.search(r"[a-z][A-Z]", words[0]):  # BirCo on bircowelding.com
                    found[words[0]] += 1
                continue
            for end in range(2, len(words) + 1):
                tail = _same_words("".join(words[1:end]))
                letters = iter(tail)
                short = rest and tail[:1] == rest[0] and all(c in letters for c in rest)
                if short or (end == 2 and _LEGAL.match(tail)):
                    found[" ".join(words[:end]).rstrip(".,")] += 1
                    break
    # Acme is audited speaks of Acme Technologies on acmetechnologies.com or acmetech.com.
    for name in [name for name in found if " " in name]:
        first = name.split()[0]
        does = re.compile(rf"{re.escape(first)} (?:is|has|holds|was|manages|operates|runs)\b")
        if len(first) > 4 and any(does.match(said.quote) for page in pages for said in page.said):
            found[first] += 1
    # What the titles of several pages end with is the name of the site.
    titles = [title[::-1] for title in dict.fromkeys(page.title for page in pages[1:])]
    same = "".join(
        takewhile(bool, (a if len({a, *b}) == 1 else "" for a, *b in zip(*titles, strict=False)))
    )
    last = same[::-1].strip(" |-\u2013\u2014:") if len(titles) > 2 else ""
    often = [last] if len(last) > 4 and re.fullmatch(_NAME, last) else []
    return [name for name, _ in found.most_common(6)] + often


# Counts of which a site can give a part, such as the homes in one city.
_BODY_COUNTS: tuple[Topic, ...] = (
    "units_managed",
    "locations",
    "hotels_managed",
    "trucks",
    "employees",
    "customers_served",
)


def _of_a_region(quote: str) -> bool:
    return any(
        not _WHOLE_REGION.search(quote, found.start(), found.end() + 25)
        for found in _IN_REGION.finditer(quote)
    )


def _fits_label(name: str, label: str) -> bool:
    """Whether a name fits a domain, as Acme Roofing, or Texas Roofers Union and tru, do."""
    words = re.findall(r"[^\W_]+", name)
    if not words:
        return False
    if label.startswith(words[0].lower()) or label in _same_words(name):
        return True
    initials = "".join(w[0] for w in words if w[0].isupper()).lower()
    letters = iter(label)
    near = len(label) - len(initials) < 2 and all(letter in letters for letter in initials)
    return len(initials) > 2 and (label.startswith(initials) or near)


_MOST_ITEMS = 100
_BY_TAIL = "aircraft listed by tail number"
_MORE_PLANES = re.compile(
    rf",? (?:and|&|plus) (?P<number>\d{{1,2}}|(?i:{_SPELLED})) (?=[A-Z][\w-]+ [\w-]*\w)"
    r"(?!.{0,40}\b(?i:hangars?|locations?|pilots?|bases?|airports?|years|employees|instructors?"
    r"|simulators?|sims?|trainers?|devices?|mechanics?|classrooms?)\b)"
)
_BY_MODEL = "aircraft named in a list"
_BY_TYPE = "aircraft types named in a list"
_FOR_SALE_PAGE = re.compile(
    r"\b(?:for sale|used|dealers?|auctions?|sales|sold|inventory|history|acquisition|management"
    r"|resources|specific training|news|parts)\b",
    re.IGNORECASE,
)
# N446P, C-GABC and G-ABCD. N95 is a mask and N 12 a road.
_TAIL = re.compile(
    r"(?<![\w-])(?:N[1-9](?:\d{2,4}|\d{1,3}[A-HJ-NP-Z]|\d{0,2}[A-HJ-NP-Z]{2})|C-[FGI][A-Z]{3}"
    r"|G-[A-Z]{4})(?![\w-])"
)
_PLANE_MAKES = (
    r"Cessna|Piper|Cirrus|Diamond|Beech(?:craft)?|Bonanza|Baron|Robinson|Tecnam|Grumman|Mooney"
    r"|American Champion|Citabria|Decathlon|Sling|Bell|Schweizer|Guimbal|Cabri|Pitts|Extra 3\d\d"
    r"|Aeronca|King Air|Citation|Learjet|Gulfstream|Challenger|Phenom|Pilatus|Daher|Socata|Liberty"
    r"|Luscombe|Alarus|Zlin|Super Cub|Skyhawk|Skylane|Archer|Warrior|Seminole|Seneca|Arrow|Hawker"
    r"|Falcon|Airbus|Sikorsky|Hughes|Enstrom|Evektor|Vans? RV"
)
_PLANE = re.compile(
    r"\W*(?P<number>\d{1,2} ?[x\u00d7]? )?(?P<year>(?:19|20)\d\d )?(?:the )?"
    rf"(?P<model>(?:{_PLANE_MAKES})[ -]+"
    r"(?!(?:training|transition|embark|pilot|aircraft|helicopters?|flight|and)\b)[\w-]+)\b.{0,60}",
    re.IGNORECASE,
)
_PLANE_PAGE = re.compile(r"\b(?:fleet|aircraft|airplanes?|planes?|helicopters?|rates)\b", re.I)


def _names_a_plane_of(planes: str, line: str) -> bool:
    """Whether a line without a number names two models and one of them is in the list."""
    models = [w.casefold() for w in re.findall(r"\b[A-Z]*-?\d+[A-Z]*\b", line)]
    return len(models) > 1 and any(model in planes for model in models)


def _aircraft_lines(page: _Page) -> tuple[str, list[tuple[str, int | None]]]:
    """The tail numbers of a page, or else what a page about the fleet lists.

    A year or a number beside a model stands for planes. A model alone is a type, and nobody can
    say how many of it there are.
    """
    name = f"{_plain_words(urlsplit(page.url).path)} {page.title}"
    if _FOR_SALE_PAGE.search(name):
        return _BY_TAIL, []
    tails = dict.fromkeys(t for line in page.lines for t in _TAIL.findall(line))
    flies = _PLANE_PAGE.search(name) or re.search(rf"\b(?:{_PLANE_MAKES})\b", " ".join(page.lines))
    if len(tails) > 1 and flies:
        return _BY_TAIL, [(tail, 1) for tail in tails]
    if not _PLANE_PAGE.search(name):
        return _BY_MODEL, []
    models: dict[str, tuple[str, int | None]] = {}
    planes: dict[str, tuple[str, int | None]] = {}
    counted = False
    for line in page.lines:
        found = _PLANE.fullmatch(line)
        if found and len(line.split()) <= 9 and not line.endswith((".", "?", "!")):
            number = int(re.sub(r"\D", "", found["number"])) if found["number"] else None
            # Cessna 172 Dual and Cessna 172 Solo are two prices of one plane.
            if number or found["year"]:
                planes.setdefault(_same_words(line), (line, number or 1))
                counted = counted or bool(number)
            else:
                models.setdefault(_same_words(found["model"]), (line, None))
    # 2 Cessna 172 and Piper Archer are at least three planes.
    if counted or len(planes) >= max(1, len(models)):
        # The title Robinson R-22 and R-44 repeats planes of the list.
        named = " ".join(line for line, _ in planes.values()).casefold()
        models = {k: v for k, v in models.items() if v[1] or not _names_a_plane_of(named, v[0])}
        return _BY_MODEL, [*planes.values(), *models.values()]
    return _BY_TYPE, [*models.values(), *planes.values()]


# 147 properties available, 41 results and Showing 1-21 of 28 results.
_RESULTS = re.compile(
    r"\W*(?:(?:search results?|showing|displaying|viewing|found|total)\W+)*"
    r"(?:(?P<from>\d{1,4} ?(?:-|\u2013|to) ?\d{1,4}) (?:of|out of|/) )?(?:about |over )?"
    r"(?P<total>\d{1,3}(?:,\d{3})+|\d{1,5})\+? (?:(?:matching|vacation|holiday|available|rental"
    r"|beach|total) )*"
    r"(?:(?P<noun>properties|rentals|homes|houses|cabins|condos|cottages|villas|units|chalets"
    r"|accommodations|lodgings?|stays)(?: (?:are|were))?"
    r" (?:available|found|listed|returned|match\w*|shown|to (?:choose|explore)|in total)"
    r"|(?:properties |rentals |homes )?(?:results?|listings?|matches)(?: found)?)\b"
    r"(?: (?:for|in|near|on|with) .{1,60})?\W*",
    re.IGNORECASE,
)
_HOME_LIST_PAGE = re.compile(
    r"\b(?:rentals?|properties|homes|houses|cabins|condos|cottages|villas|chalets|lodging"
    r"|accommodations|stays|search|results|availability|listings)\b",
    re.IGNORECASE,
)
_NIGHTS = re.compile(
    r"\b(?:vacation(?:s| rentals?| homes?| propert(?:y|ies))|holiday (?:rentals?|homes?|lets?)"
    r"|cabin rentals|beach rentals|short[- ]term rentals?|getaways?|check[- ]?(?:in|out)"
    r"|arriv(?:al|e)|depart(?:ure)?|nightly|per night|nights?|guests?|sleeps|airbnb|vrbo)\b",
    re.IGNORECASE,
)
_FOR_GUESTS = re.compile(r"\b(?:vacation|holiday|short[- ]term|nightly)\b", re.IGNORECASE)
_MONTHS = re.compile(
    r"\b(?:tenants?|residents?|lease|leasing|landlords?|evictions?|rent collection"
    r"|(?:rental )?applications?|hoas?|vacanc(?:y|ies)|apartments?|maintenance requests?)\b",
    re.IGNORECASE,
)


_VIEW_ALL = re.compile(
    r"\W*(?:view|see|browse|explore|show|search) (?:all )?(?:of )?(?:our )?"
    r"(?P<total>\d{1,3}(?:,\d{3})+|\d{1,5}) (?:vacation |rental |holiday |beach )?"
    r"(?P<noun>properties|rentals|homes|houses|cabins|condos|cottages|villas|chalets|stays)\W*",
    re.IGNORECASE,
)
# A page with homes for pets or with two bedrooms shows a part of them.
_PART_OF_HOMES = re.compile(
    r"\b(?:pets?|dogs?|bed(?:room)?s?|br|pools?|hot tubs?|\w+front|views?|luxury|deals?|specials?"
    r"|featured|new|large|monthly|couples?|famil(?:y|ies)|groups?)\b",
    re.IGNORECASE,
)
# 91 rentals above a list. Several such lines are numbers for one place each.
_BARE_TOTAL = re.compile(
    r"\W*(\d{1,3}(?:,\d{3})+|\d{1,5}) (?:vacation |rental |holiday )?"
    r"(?:properties|rentals|homes|houses|cabins|condos|cottages|villas|units|chalets|stays)\W*",
    re.IGNORECASE,
)


def _bare_total(page: _Page) -> list[tuple[int, str, _Page]]:
    lines = page.lines
    found = {
        line: int(match[1].replace(",", ""))
        for at, line in enumerate(lines)
        # 15 states and 30 properties side by side are what the company says about itself.
        if (match := _BARE_TOTAL.fullmatch(line))
        and not any(
            near != line and re.match(r"\W*\d[\d,.]*\+? ?[A-Za-z]+(?: [A-Za-z]+)?\W*$", near)
            for near in lines[max(0, at - 1) : at + 2]
        )
    }
    return [(n, line, page) for line, n in found.items()] if len(found) == 1 else []


def _lets_by_night(home: _Page) -> bool:
    """Whether a home page lets to guests. Its list then holds every home and not the free ones."""
    text = f"{home.title} {' '.join(home.lines)}"
    nights = len(_NIGHTS.findall(text))
    return nights > 2 and nights > len(_MONTHS.findall(text))


_MACHINE_MAKES = (
    r"Haas|HAAS|Mazak|MAZAK|Okuma|OKUMA|Amada|AMADA|Trumpf|TRUMPF|Mori[- ]Seiki|DMG|Doosan|DOOSAN"
    r"|Hurco|HURCO|Fadal|FADAL|Bridgeport|Makino|Fanuc|FANUC|Sodick|Charmilles"
    r"|Brown (?:&|and) Sharpe|Mitutoyo|Krauss[- ]?Maffei|Toyoda|Matsuura|Kitamura"
    r"|Hyundai[- ]Wia|Hwacheon|Daewoo|Tsugami|Tornos|Hardinge|Hitachi Seiki|Nakamura|Miyano"
    r"|Hermle|Mikron|Kuraki|Clausing|LeBlond|Lodge (?:&|and) Shipley|Warner (?:&|and) Swasey"
    r"|Acme[- ]Gridley|Brother Speedio|Leadwell|Milltronics|Prototrak|ProtoTRAK|DoAll|Accurpress"
    r"|Accurpress|Strippit|LVD|Bystronic|Finn-?Power|Salvagnini|Prima Power|Euromac|Omax|OMAX"
    r"|Motoman|Yaskawa|KUKA|Blanchard|Okamoto|Harig|Sunnen|Reishauer|Milacron|Netstal|Arburg"
    r"|Biesse|Holzma|Homag|Onsrud|Thermwood|Altendorf|Swiss[- ]?Star"
)
# Names that are also a city, a person or another trade, so a kind of machine must stand beside.
_OTHER_MAKES = (
    r"Cincinnati|CINCINNATI|Engel|Nissei|Toyo|Citizen|Star|Toshiba|Giddings|Lucas|Kent|Monarch"
    r"|Davenport|Femco|Kia|Samsung|Ganesh|Lagun|Hyd-?Mech|HEM|Marvel|Durma|Pacific|Wysong|Verson"
    r"|Bliss|Minster|Komatsu|Aida|Niagara|Mitsubishi|Piranha|Scotchman|Geka|Flow|Hypertherm"
    r"|Messer|ESAB|Miller|Lincoln|ABB|Kawasaki|Chevalier|Studer|Landis|Mattison|Gleason"
    r"|Heidelberg|Komori|Faro|FARO|Hexagon|Nikon|Husky|Sumitomo|Demag|Van Dorn|SCM|Multicam|UR-?\d+"
)
_MACHINE_WORDS = (
    rf"{_WORDS['numbers']['machines']['nouns']}|{_WORDS['numbers']['machines']['one']}"
    r"|press(?:es)?|brakes?|shears?|saws?|bandsaws?|punch(?:es)?|welders?|edm|cmms?|routers?"
    r"|drills?|iron ?workers?|water ?jets?|molding machines?|ovens?|furnaces?|machining cent(?:er"
    r"|re)|benders?|tappers?|broach(?:es)?|hobbers?|shapers?|cutters?|cranes?|deburr\w*"
    r"|comparators?|spot gun|grinder|laser|robots?"
)
_NO_COUNT = (
    r"(?!(?:tons?|tonne|axis|inch|in|foot|feet|ft|hp|kw|kva|mm|cm|lbs?|x|amps?|watts?|taper|station"
    r"|years?|series)\b|[\u2032\u2033\u2019\u201d\"'\u00bc\u00bd\u00be])"
)
_MACHINE_COUNT = re.compile(
    rf"^\W*(?:\((?P<ringed>\d{{1,3}})\+?\)|(?P<first>\d{{1,2}}) ?\+?(?: ?[xX\u00d7](?= )|ea\.?|each"
    rf"| ?[-\u2013:|])?)(?: \|)? +{_NO_COUNT}(?=[A-Za-z\d\u00bc-\u00be])"
    r"|\W(?P<last>\d{1,2}) (?:units?|machines|each|ea\.?)$",
    re.IGNORECASE,
)
_MACHINE_IN_BRACKETS = re.compile(
    r"[\[(] ?(?:qty\W{0,3}|x ?)?(?P<number>\d{1,2})(?: ?x| units?)? ?[\])]"
    r"(?! ?(?:[\d.]+ ?(?:[\"\u201d\u2033]|in\b|inch\b)?[ -]?)?"
    r"(?:position|station|tool|pallet|pocket|axis|hp|ton)s?\b)",
    re.IGNORECASE,
)
# Blanchard Grinding up to 86" Diameter is what the shop can do and no machine.
_HOW_LARGE = re.compile(r"\b(?:grinding|turning|milling|boring|cutting) (?:up )?to \d", re.I)
_COUNTED = "Counted from the list on the page. The company does not say it."
_MORE_LISTED = " A line that names no known kind or maker is not counted, so there can be more."
_KIND_OF_MACHINE = re.compile(
    r"^(?:spindle|axis|head|station|position|pallet|color|cavity)\b(?! ?-)|\bmachine shop",
    re.IGNORECASE,
)
_MACHINE_PAGE = re.compile(
    r"\b(?:equipment|machines?|machinery|machining|capabilit\w+|facilit\w+|shop|tooling|cnc"
    r"|fabricat\w+|manufacturing|technology|list|mills?|milling|turning|welding|plant)\b",
    re.IGNORECASE,
)


def _makes(names: str) -> re.Pattern[str]:
    """The names as written and in capitals. Haas is a make, and haas can be anything."""
    capitals = re.sub(r"(?<!\\)[a-z]+", lambda word: word[0].upper(), names)
    return re.compile(rf"(?<![\w-])(?:{names}|{capitals})(?![a-z])")


_MADE = _makes(_MACHINE_MAKES)
_MAYBE_MADE = _makes(_OTHER_MAKES)
_ADDRESS = re.compile(
    r"\b(?:street|st|avenue|ave|road|rd|drive|dr|suite|ste|blvd|highway|hwy|lane|ln|parkway)\b\.?"
    r"|\b[A-Z]{2},? \d{5}\b",
    re.IGNORECASE,
)
_IS_MACHINE = re.compile(rf"\b(?:{_MACHINE_WORDS})\b", re.IGNORECASE)
_IS_TEXT = re.compile(
    r"\b(?:we|our|you|your|is|are|was|were|have|has|can|will|with our|call|contact|learn|read|click"
    r"|repairs?|parts for|service for|training|software)\b|[.!?]$",
    re.IGNORECASE,
)


def _machine_lines(page: _Page) -> tuple[str, list[tuple[str, int | None]]]:
    """The lines of a page that name one machine each, with the number that stands beside it."""
    unit = "machines listed"
    name = f"{_plain_words(urlsplit(page.url).path)} {page.title}"
    if _FOR_SALE_PAGE.search(name):
        return unit, []
    items: list[tuple[str, int | None]] = []
    places: list[int] = []
    seen: dict[str, int] = {}
    about = bool(_MACHINE_PAGE.search(name))
    for at, line in enumerate(page.lines):
        words = len(line.split())
        if words > 24 or len(line) > 220 or _IS_TEXT.search(line) or _HOW_LARGE.search(line):
            continue
        if _ADDRESS.search(line) and not re.search(r"\bST-?\d", line):  # Haas ST-30
            continue
        number = _machine_number(line)
        kind = _IS_MACHINE.search(line)
        made = _MADE.search(line) and (kind or (words > 1 and (about or re.search(r"\d", line))))
        if not (made or (kind and (number or _MAYBE_MADE.search(line)))):
            continue
        key = line.casefold()
        if key in seen and at - seen[key] > 3:
            continue  # the same list again, for telephones
        seen[key] = at
        places.append(at)
        items.append((line, number))
    made_by = sum(bool(_MADE.search(t) or _MAYBE_MADE.search(t)) for t, _ in items)
    # Three models in a row are a list on a home page too.
    row = 0
    for at, (line, _) in zip(places, items, strict=True):
        model = bool(_MADE.search(line) and re.search(r"\d", line)) and len(line.split()) <= 10
        row = (row + 1 if at - 1 in places else 1) if model else 0
        about = about or row > 2
    if len(items) < (3 if about else 6) or (made_by < 2 and len(items) < 4):
        return unit, []
    return unit, items


def _machine_number(line: str) -> int | None:
    # 10 MIG welders - 3 TIG welders are two counts on one line.
    parts = [p for p in re.split(r" [\u2013\u2014-] |; |, (?=\(?\d)", line) if p.strip()]
    counts = [_one_number(part) for part in parts if _IS_MACHINE.search(part)]
    several = [number for number in counts if number]
    if len(several) > 1 and len(several) == len(parts):
        return sum(several)
    return _one_number(line)


def _one_number(line: str) -> int | None:
    if found := _MACHINE_COUNT.search(line):
        return int(found["ringed"] or found["first"] or found["last"]) or None
    inside = _MACHINE_IN_BRACKETS.search(line)
    return (int(inside["number"]) or None) if inside else None


class _Claims:
    """Reads the sentences of one site."""

    def __init__(self, visit: _Visit, root: str, topics: Iterable[str]) -> None:
        self.visit = visit
        self.topics = set(topics)
        self.rows: list[dict[str, Any]] = []
        self.lists: list[dict[str, JsonValue]] = []
        self._timelines: dict[str, dict[str, str]] = {}
        self.left_out = 0
        self._seen: set[tuple[object, ...]] = set()
        # Ridgeline Movers is the owner of ridgelinemovers.com.
        parts = root.split(".")
        # Of stores.globex.com the second word is the name.
        label = parts[len(parts) > 2 and bool(_A_PART_OF_IT.fullmatch(parts[0]))][:40]
        named = [p.site_name for p in visit.pages]
        for title in [p.title for p in visit.pages[:1]]:
            parts = [part.strip() for part in re.split(r" [|\u2013\u2014-] |: ", title)]
            named += [p for p in parts if _fits_label(p, label)]
        for said in (said for p in visit.pages for said in p.said):
            if owner := _COPYRIGHT.search(said.quote):
                named.append(owner["name"])
        named += _names_like(label, visit.pages)
        named += _short_names(named, visit.pages)
        spaced = r"[\s&'’.,-]*".join(re.escape(c) for c in label)
        spaced = spaced.replace(_AND_SPACED, rf"(?:{_AND_SPACED}|&)")  # stopandgo is Stop & Go
        longest = sorted((n for n in named if len(n) > 3 or n.isupper()), key=len, reverse=True)
        names = [re.sub("['\u2019]", "['\u2019]", re.escape(n)) for n in longest] + [spaced]
        # Care of care.com is a name and care is a word, so a name starts with a capital.
        self._name = rf"(?<!\w)(?=(?-i:[A-Z0-9]))(?:{'|'.join(names)})(?!\w)"
        self._own = re.compile(
            rf"{_OWN}|{self._name}|\b(?:the|this) (?:{_FIRM}|brand|chain|franchise)\b"
            r"|(?<!in )(?<!of )\b(?:the|this) (?:[\w-]+ )?portfolio\b",
            re.IGNORECASE,
        )
        self._own_name = re.compile(self._name, re.IGNORECASE)
        firm = (
            rf"(?:\bwe\b|\bI\b|{self._name}(?:,? (?:Inc|LLC)\b\.?)?"
            rf"|\b(?:our|the|this) (?:(?!{_OF_OTHERS}\b)[\w-]+ ){{0,3}}?{_FIRM}\b)"
        )
        body = rf"\bour (?:(?!{_OF_OTHERS}\b)[\w-]+ ){{0,3}}?(?:{_BODY}|{_SITE_KIND})\b"
        # Today we own 28 trucks. If somebody else stands before we, the verb is not ours alone.
        self._holds = re.compile(
            rf"(?:(?:^|[,:;] |^\W*(?:as of|in|today|now|currently)\b[^,;]{{0,40}}? )\W*"
            rf"(?:{firm}|{body})(?: (?:also|now|still|today|currently|proudly))* "
            rf"|^\W*(?=manag(?:es|ing)\b))(?P<how>(?:{_DEED}{_JOIN})*{_DEED}){_STRAIGHT}",
            re.IGNORECASE,
        )
        has = rf"(?:{_VERB}|ran|operated|managed|owned|employed|leased)"
        has = (
            rf"(?:{firm}|{body}|\bit\b|\bthere\b)(?: and (?:its|our) subsidiaries)?"
            rf"(?: {_ADVERB})* {has}(?:{_JOIN}{_DEED})*{_STRAIGHT}"
        )
        self._has = re.compile(rf"^\W*(?:all )?(?:of )?(?:our )?$|{has}", re.IGNORECASE)
        self._dated = re.compile(
            rf"(?:^|[.;:] |\b(?:and|but) )\W*(?:as of|in) {_DATE}(?:,? {has}|\W*$)", re.IGNORECASE
        )
        # Another company as the subject of the verb that holds the number.
        us = rf"(?:us\b|ours\b|{self._name}|(?:the|our) {_FIRM}\b)"
        other = rf"(?!{self._name})(?-i:[A-Z])[\w&.'\u2019-]*"
        other = rf"(?:the )?{other}(?: (?:of |& ?)?{other})*(?:,? (?:Inc|LLC|Corp)\b\.?)?"
        does = rf"(?: {_ADVERB})* {_VERB}{_UP_TO_IT}"
        self._company_first = re.compile(
            rf"(?:\bwe|{self._name}|\b(?:our|the) {_FIRM})(?:,|,? (?:and|or|&))?\W*$", re.IGNORECASE
        )
        self._kin_has = re.compile(
            rf"(?:^|[.;:,(\u2013\u2014-] ?|\b(?:and|but|while|where|because|so|that|today|now) "
            rf"|\b{_BODY} of |^\W*(?!{self._own.pattern}){other} (?:is|was|became) )\W*"
            rf"(?P<who>(?!\w+ {self._name}(?!['\u2019]))"
            rf"(?:(?:\b(?:our|its|the)|{self._name}['\u2019]s?)"
            rf" (?:(?!team|staff|crew)[\w-]+ ){{0,2}}?{_KIN_FIRM}"
            rf"|\ban? (?:sister|affiliated) {_A_FIRM}"
            rf"|(?:an? )?(?:affiliate|subsidiary|(?:parent|sister)(?: {_A_FIRM})?)"
            rf"(?= (?:of|to) {us}))"
            rf"(?:['\u2019]s? {_BODY}| (?:of|to) {us})?)"
            rf"(?:,? \(?{other}\)?)?(?:, (?:an?|all|based) [^.,;]{{1,60}})?[,)]*(?: whose {_BODY})?"
            rf"(?:(?: (?:(?!\b(?:we|our|who|which|that)\b|{self._name})[^.,;]){{1,60}})?"
            rf",? and(?: it)?)?{does}",
            re.IGNORECASE,
        )
        other = rf"{other}(?: in \d{{4}})?"
        a_firm = rf"(?:an?|(?<=, )the) (?:[\w'\u2019-]+ ){{0,5}}?{_A_FIRM}"
        self._linked_has = re.compile(
            # Owned by Globex, which has 640 trucks. A dealer of Globex that has 28 is itself.
            rf"(?:\b{_OWNER_LINK} {a_firm},? (?:which|that)"
            rf"|\b{_ANY_LINK} {other},? (?:which|{a_firm} (?:which|that))){does}"
            # A franchise of a brand with 500 locations
            rf"|\b{_OWNER_LINK} (?:{other}, )?{a_firm} with\W*(?:[\w-]+ ){{0,3}}$"
            # Globex, which owns us, has 640 trucks.
            rf"|(?:\bwhich|\bthe {_A_FIRM} that|(?-i:[A-Z])[\w&.'\u2019-]*,? (?:Inc|LLC|Corp|Group"
            r"|Corporation|Company|Co|Holdings?|Brands?|Partners|Industries|Enterprises|Capital"
            r"|Equity|International|Global)\b\.?) (?:owns?|acquired|bought|backs)"
            rf" {us}(?: in \d{{4}})?,?(?: and)?{does}",
            re.IGNORECASE,
        )
        # We trained 700 employees for local plants.
        self._taught = re.compile(
            rf"(?:\bwe|{self._name}|\b(?:our|the|this) (?:[\w-]+ )?(?:{_FIRM}|{_BODY}|trainers"
            rf"|instructors))(?:['\u2019]ve| has| have)?(?: {_ADVERB})* (?:trained|certified"
            r"|licensed|equipped|insured|taught)\W*$",
            re.IGNORECASE,
        )
        self._franchise_has = re.compile(
            rf"\b(?:the|this) (?:franchise|brand|chain|network|system)(?: {_ADVERB})* {_HAS_THEM}"
            rf"{_UP_TO_IT}",
            re.IGNORECASE,
        )
        self._firm_did = re.compile(
            rf"{firm}(?: {_ADVERB})* (?:had|ran|operated|managed|owned|employed|leased|oversaw"
            rf"|kept){_UP_TO_IT}",
            re.IGNORECASE,
        )
        # A site of rental homes or of hotels need not say so again beside each number.
        about = " ".join([*named, *(p.title for p in visit.pages[:1])])
        home = visit.pages[0].text if visit.pages else ""
        self._letting = bool(_LETTING.search(about))
        self._lodging = bool(_LODGING.search(about)) or len(_LODGING.findall(home)) > 4
        self._was_created = re.compile(
            rf"(?:{self._name}|\bwe|\b(?:the|our|this) {_FIRM})(?: \([^)]*\))? (?:was|were) $", re.I
        )
        self._did_it = re.compile(
            rf"(?:{self._name}|\bit|\b(?:the|our|this) {_FIRM})"
            r"(?: (?!family)\w+ly| also| then)?\W*$",
            re.I,
        )
        self._was_born = re.compile(
            rf"(?:^|[,;:] )(?:and )?(?:the )?(?:{self._name}|(?:our|this|the) {_FIRM}) was $", re.I
        )
        # Globex is a leader, our family firm serves you, and see how Globex grew.
        self._own_clause = re.compile(
            rf"\W*(?:(?:see|discover|learn|explore|read|find out|meet)\b[^.;]*?{self._name}"
            rf"|{self._name}|we\b|(?:our|the|this) (?:[\w-]+ )?{_FIRM}\b)",
            re.I,
        )
        # We have been a supplier since 1966. Globex, your baker since 1999.
        self._has_been = re.compile(
            rf"^\W*(?:(?:we|{self._name})(?: has| have|['\u2019]ve) (?:\w+ly )?been"
            r" (?:an?|the|your)"
            rf"|{self._name},? (?:is )?(?:an?|the|your)) [^;:]{{3,90}}$",
            re.I,
        )
        # For over 30 years, Globex has made salsa.
        self._for_years = re.compile(
            rf"\W*(?:for|over|during)(?: the)?(?: past| last)?\W*(?:we|{self._name})"
            r"(?:['\u2019]ve| has| have) .*",
            re.I,
        )
        self._since_then = re.compile(rf",? (?:the )?(?:we|{self._name}){_HAS_DONE}", re.I)
        # Globex Cares is a program with a start of its own.
        self._program = re.compile(rf"\W*{self._name} (?-i:[A-Z])", re.I)
        self._names = [_same_words(label), *(_same_words(n) for n in named if len(n) > 3)]
        self._label = label
        self._bare: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        # Other companies that a page introduces with the year of their start.
        self._others: dict[str, set[str]] = {}

    def run(self) -> list[dict[str, Any]]:
        for page in self.visit.pages:
            for said in page.said:
                if len(said.text) > 3000:
                    continue
                if said.where != "image label":
                    self._numbers(page, said)
                    if "founded" in self.topics:
                        self._founded(page, said)
                    if "van_line_agent" in self.topics:
                        self._van_lines(page, said)
                self._standards(page, said)
            self._data(page)
        self._count_lists()
        if "units_managed" in self.topics:
            self._search_totals()
        for rows in self._bare.values():
            if len({(r["low"], r["high"]) for r in rows}) > 1:  # 10 employees, 50 employees
                for row in rows:
                    row["status"], row["status_reason"] = "mentions", _UNCLEAR
        self._leave_lists()
        self._leave_older()
        self._leave_brand_totals()
        self._leave_branches()
        self._leave_regions()
        self._leave_directories()
        self._leave_lone_years()
        # A page about one standard names it in every line.
        named: Counter[tuple[str, str]] = Counter()
        kept = []
        for row in self.rows:
            if row["standard"] and row["status"] == "mentions":
                named[row["topic"], row["standard"]] += 1
                if named[row["topic"], row["standard"]] > 3:
                    self.left_out += 1
                    continue
            kept.append(row)
        self.rows = kept
        rank = {"mentions": 3} | dict.fromkeys(("counted", "listed", "part", "brand_total"), 1)
        rank |= dict.fromkeys(("types_only", "past", "planned", "pursuing", "not_certified"), 2)
        self.rows.sort(key=lambda r: (_TOPICS.index(r["topic"]), rank.get(r["status"], 0)))
        return self.rows

    def _count_lists(self) -> None:
        """Machines or aircraft that a page lists one by one, counted from the fullest list."""
        for topic, read in (("machines", _machine_lines), ("aircraft", _aircraft_lines)):
            if topic not in self.topics:
                continue
            found = [(page, *read(page)) for page in self.visit.pages]
            # Planes say more than the types on another page.
            page, unit, items = max(
                found,
                key=lambda f: (f[1] == _BY_TAIL and len(f[2]) > 1, len(f[2])),
                default=(None, "", []),
            )
            if page is None or len(items) < 3 - (unit == _BY_TAIL):
                continue
            types = unit == _BY_TYPE
            total = sum(number or 1 for _, number in items)
            # A line without a number counts as one, so there can be more.
            sure = unit == _BY_TAIL or all(number for _, number in items)
            shown: list[JsonValue] = [{"text": t, "quantity": n} for t, n in items[:_MOST_ITEMS]]
            self.lists.append(
                {
                    "topic": topic,
                    "page_url": page.url,
                    "counted": total,
                    "count_is_a_floor": not sure and not types,
                    "unit": unit,
                    "items": shown,
                    "items_total": len(items),
                }
            )
            # Each line of the list would be a statement of its own.
            lines = {text.casefold() for text, _ in items}
            self.rows = [
                row
                for row in self.rows
                if row["topic"] != topic
                or row["page_url"] != page.url
                or not any(row["quote"].casefold() in line for line in lines)
            ]
            for told in self.rows:  # VDF 250, 2 Machines: how many of the line above it
                if (
                    told["topic"] == topic == "machines"
                    and told["page_url"] == page.url
                    and told["status"] == "stated"
                    and told["low"] < total
                    and re.match(r"(?i)\W*\d+ machines?\b(?! shops?\b)", told["quote"])
                ):
                    told["status"], told["status_reason"] = "part", _LINE_OF_LIST
            quote = " | ".join(text for text, _ in items)
            if types:
                self._add(
                    page,
                    _Said(quote, quote, "list on the page"),
                    topic,
                    ("types_only", _TYPES.format(total)),
                    (0, 1),
                    unit=unit,
                )
            elif row := self._add(
                page,
                _Said(quote, quote, "list on the page"),
                topic,
                ("counted", _COUNTED + (_MORE_LISTED if topic == "machines" else "")),
                (0, 1),
                (total, total if sure else None, "exact" if sure else "at least"),
                unit=unit,
            ):
                row["bound"] = "counted from a list"

    def _search_totals(self) -> None:
        """How many homes the site's own search shows, on a site that lets by the night."""
        totals: list[tuple[int, str, _Page]] = []
        for page in self.visit.pages:
            lists = _HOME_LIST_PAGE.search(f"{_plain_words(urlsplit(page.url).path)} {page.title}")
            for line in page.lines:
                found = _RESULTS.fullmatch(line)
                if not found:  # View all 49 homes
                    found = _VIEW_ALL.fullmatch(line)
                if found and (found["noun"] or lists):
                    totals.append((int(found["total"].replace(",", "")), line, page))
            if lists and page is not self.visit.pages[0]:
                totals += _bare_total(page)
        shown = {(line.casefold(), page.url) for _, line, page in totals}
        for row in self.rows:
            if (row["quote"].casefold(), row["page_url"]) in shown and row["status"] == "mentions":
                row["status_reason"] = _TO_LET_NOW
        if not totals or max(totals, key=lambda t: t[0])[0] < 2:
            return
        total, line, page = max(totals, key=lambda t: t[0])
        # An estate agent keeps the homes for guests on a page of their own.
        name = f"{_plain_words(urlsplit(page.url).path)} {page.title}"
        if not (_lets_by_night(self.visit.pages[0]) or _FOR_GUESTS.search(name)):
            return
        self.rows = [r for r in self.rows if (r["quote"].casefold(), r["page_url"]) not in shown]
        self._seen = {key for key in self._seen if (key[1], page.url) not in shown}
        more = max(
            (
                r["low"] or 0
                for r in self.rows
                if r["topic"] == "units_managed"
                if r["status"] == "stated"
            ),
            default=0,
        )
        path = _plain_words(urlsplit(page.url).path)
        part = more > 2 * total or (
            not line.casefold().startswith("view") and _PART_OF_HOMES.search(path)
        )
        added = self._add(
            page,
            _Said(line, line, "search results"),
            "units_managed",
            ("part", _PART_OF_LIST) if part else ("listed", _SEARCH_TOTAL),
            (0, 1),
            (total, total, "exact"),
            unit="homes shown by the site's search",
        )
        if added:
            added["bound"] = "counted by the site's search"

    def _leave_lists(self) -> None:
        """120 rooms, 90 rooms and 210 rooms on one page are three hotels and no total."""
        lists = {"units_managed", "guest_rooms", "facility_size"}
        counts: dict[tuple[str, str], set[object]] = {}
        for row in self.rows:
            if row["topic"] in lists and row["low"] is not None and row["low"] == row["high"]:
                counts.setdefault((row["topic"], row["page_url"]), set()).add(row["low"])
        whole = r"\b(?:total|portfolio|across|management|manag(?:ed?|es|ing)|combined|we)\b"
        for row in self.rows:
            several = len(counts.get((row["topic"], row["page_url"]), ())) > 3
            if several and row["status"] == "stated" and row["bound"] in ("exact", "about"):
                if not re.search(whole, row["quote"], re.IGNORECASE):
                    row["status"], row["status_reason"] = "mentions", _LISTED

    def _leave_older(self) -> None:
        """A tile of 650 hotels is a total over time if a sentence says 130 under management now."""
        now = re.compile(
            r"\b(?:now|currently|today)\b[^.;]{0,30}\bunder management\b", re.IGNORECASE
        )
        current = {
            row["topic"]: row["low"] or 0
            for row in self.rows
            if row["status"] == "stated"
            and now.search(row["quote"])
            and not _of_a_region(row["quote"])
        }
        # 40,000 units managed speaks of today as well.
        today = re.compile(r"\bmanage[sd]?\b|\bmanaging\b|\bunder management\b|\blargest\b", re.I)
        for row in self.rows:
            most = current.get(row["topic"])
            if today.search(row["quote"]):
                continue
            if most and row["status"] == "stated" and (row["low"] or 0) > 1.5 * most:
                row["status"], row["status_reason"] = "mentions", _SMALLER

    def _leave_brand_totals(self) -> None:
        """300 offices nationwide on the site of one office are the offices of the brand."""
        if not any(_FRANCHISE.search(s.quote) for page in self.visit.pages for s in page.said):
            return
        rows = [
            row
            for row in self.rows
            if row["topic"] in _BODY_COUNTS
            and row["status"] == "stated"
            # A company that runs hotels under many brands still counts its own.
            and row["topic"] != "hotels_managed"
            and _BRAND_WIDE.search(row["quote"])
        ]
        # On globexmoving.com, Globex Moving has 300 offices is the total of the company itself.
        if any(len(self._label) > 3 and self._label in _same_words(r["quote"]) for r in rows):
            return
        for row in rows:
            row["status"], row["status_reason"] = "brand_total", _OF_BRAND

    def _leave_branches(self) -> None:
        """220 homes of our Dayton office are the homes of one office, whoever else has some."""
        for row in self.rows:
            if row["topic"] in _ONE_TRUTH | {"service_bays"} and row["status"] == "stated":
                kind = rf"(?!from |in ).*\b(?:{_SITE_KIND}|team|crew|staff)\b"
                if re.match(kind, row["scope"] or "", re.I):
                    row["status"], row["status_reason"] = "part", _OF_BRANCH

    def _leave_regions(self) -> None:
        """12,000 homes in one city are a part if the company says 40,000 in all."""
        for topic in _BODY_COUNTS:
            rows = [
                row
                for row in self.rows
                if row["topic"] == topic and row["status"] == "stated" and row["low"]
            ]
            most = max((row["low"] for row in rows), default=0)
            regions = {
                found[0].casefold()
                for row in rows
                for found in _IN_REGION.finditer(row["quote"])
                if _of_a_region(row["quote"])
            }
            # The Aspen Snowmass area is Aspen Snowmass.
            regions = {
                name
                for name in (
                    re.sub(
                        r"^(?:in|across|throughout|within|around|covering|serving) (?:the )?", "", n
                    )
                    for n in regions
                )
                if name
            }
            regions = {n for n in regions if not any(n != o and n.startswith(o) for o in regions)}
            # 80 stores in Ohio, 90 stores in Iowa and no line for all of them
            only = len(regions) > 1 and all(_of_a_region(row["quote"]) for row in rows)
            only = only and len({row["low"] for row in rows}) > 1
            for row in rows:
                if _of_a_region(row["quote"]) and (only or row["low"] * 1.2 < most):
                    reason = _OF_REGIONS if only else _OF_REGION
                    row["status"], row["status_reason"] = "part", reason

    def _leave_directories(self) -> None:
        """We and our mean somebody else on a page that introduces many companies."""
        leads = re.compile(rf"\W*(?:[\w-]+,? ){{0,4}}?{self._name}", re.I)
        unnamed: dict[str, list[dict[str, Any]]] = {}
        for row in self.rows:
            told = row["status"] != "mentions" and row["found_in"] != "structured data"
            if told and not leads.match(row["quote"]):
                unnamed.setdefault(row["page_url"], []).append(row)
        for url, rows in unnamed.items():
            # No company starts in four different years.
            years = {r["low"] for r in rows if r["unit"] == "year"}
            names = self._others.get(url, set())
            if len(names) > 2 or len(names) + len(years) > 3:
                for row in rows:
                    row["status"], row["status_reason"] = "mentions", _SEVERAL

    def _leave_lone_years(self) -> None:
        """A loose year given once is doubtful if the site gives another one again and again."""
        years = [r for r in self.rows if r["unit"] == "year" and r["status"] == "stated"]
        told = Counter(row["low"] for row in years)
        for row in years:
            sure = _EXPLICIT.search(row["quote"])
            if not sure and told[row["low"]] == 1 and max(told.values()) > 2:
                row["status"], row["status_reason"] = "mentions", _OTHER_YEAR

    def best(self, limit: int) -> list[dict[str, Any]]:
        """The rows to show. Mentions go first when there are too many."""
        by_worth = sorted(self.rows, key=lambda r: r["status"] == "mentions")[:limit]
        return [row for row in self.rows if any(row is kept for kept in by_worth)]

    def _add(
        self,
        page: _Page,
        said: _Said,
        topic: str,
        status: tuple[str, str | None],
        span: tuple[int, int],
        amount: tuple[int | None, int | None, str] | None = None,
        **facts: str | None,
    ) -> dict[str, Any] | None:
        doubt = _QUOTED if _OPEN.search(said.text[: span[0]]) else said.doubt
        if doubt == _PRICED and (amount is None or self._own.search(said.text)):
            doubt = None
        if doubt and status[0] != "mentions":
            status = "mentions", doubt
        year = self._years_of(page).get(said.quote.casefold())
        if year and status[0] == "stated" and topic != "founded":
            status = "past", f"The page tells it in its history under {year}."
        low, high, bound = amount or (None, None, None)
        key = (topic, said.quote.casefold(), low, high, facts.get("standard"), facts.get("unit"))
        if key in self._seen:
            return None
        self._seen.add(key)
        text = said.quote
        if cut := len(text) > 600:
            start = text.rfind(" ", 0, max(0, span[0] - 200)) + 1
            text = text[start : span[1] + 200].rsplit(" ", 1)[0]
        row = {
            "topic": topic,
            "status": status[0],
            "status_reason": status[1],
            "low": low,
            "high": high,
            "bound": bound,
            "comparison": facts.get("comparison", _COMPARED.get(str(bound))),
            "unit": facts.get("unit"),
            "relation": facts.get("relation"),
            "scope": facts.get("scope"),
            "as_of": self._as_of(said.text, *span),
            "standard": facts.get("standard"),
            "certificate_number": facts.get("certificate_number"),
            "quote": text,
            "quote_is_cut": cut,
            "found_in": said.where,
            "page_url": page.url,
            "page_date": page.dated,
            "read_at": self.visit.read_at,
        }
        self.rows.append(row)
        return row

    def _years_of(self, page: _Page) -> dict[str, str]:
        """The lines of a history page with the year that stands above each."""
        if page.url not in self._timelines:
            heads = [i for i, line in enumerate(page.lines) if _A_YEAR.fullmatch(line)]
            told: dict[str, str] = {}
            years = {page.lines[i] for i in heads}
            for at, end in pairwise([*heads, len(page.lines)]):
                if len(years) < 3 or int(page.lines[at][:4]) >= datetime.now(UTC).year - 1:
                    continue
                for line in page.lines[at + 1 : min(end, at + 4)]:
                    for part in (line, *_sentences(line)):
                        told[part.casefold()] = page.lines[at][:4]
                        told[f"{page.lines[at]} {part}".casefold()] = page.lines[at][:4]
            self._timelines[page.url] = told
        return self._timelines[page.url]

    def _led(self, before: str, topic: Topic, counted: str) -> str:
        """The words from we, our or the company's name to a number the company calls its own."""
        for own in reversed(list(self._own.finditer(before))):
            since = _SELF.sub("'re a firm", before[own.end() :])
            if len(since) > 110 or _THEIRS.search(since):
                break
            goods = own[0].lower() == "our" or re.match(r"['\u2019]s", since)
            if topic == "locations" and (placed := _PLACED.search(since)):
                theirs = placed["at"].lower() in ("inside", "within") or (
                    goods and placed["how"].lower() not in ("based", "located")
                )
                staff = not goods or _PEOPLE.search(since)
                return since if staff and not theirs and _ANY_SITE.search(counted) else ""
            if _DIRECT.fullmatch(since) or (topic == "locations" and _FROM_SITES.search(since)):
                return since or " "
            if topic == "units_managed" and _EACH_ONE.search(since):
                break
            if topic in ("trucks", "technicians", "machines") and _WITH.search(since):
                return since  # we serve Ohio with 45 trucks
            if topic == "trucks" and _HAULS.fullmatch(since):
                return since
            found = list(_OWN_VERBS[topic].finditer(since))
            subject = own[0].lower() in ("we", "us")
            if found:
                lead, last = since[: found[-1].start()], found[-1]
                tail = since[last.end() :]
                grown = re.match(r"gr[eo]w|expand|increas|reach", last[0], re.IGNORECASE)
                away = _NOT_KEPT.search(tail) or (not grown and re.search(r"\bto\W*$", tail))
                away = away or (goods and _NEW_SUBJECT.search(lead))
                joined = re.search(r"(?:\band|,)" + _BEFORE_VERB + "$", lead)
                after_verb = re.fullmatch(_BEFORE_VERB, lead) or joined or len(found) > 1
                passed_on = re.search(r"\b(?:that|which|who|to)" + _BEFORE_VERB + "$", lead)
                if not away and (after_verb or not (subject or passed_on)):
                    return since
            if subject:
                break
        return ""

    def _whose(self, text: str, start: int, end: int, topic: Topic) -> tuple[str, str | None]:
        """Whether a number is the company's own, today's and a plain statement."""
        before, after = text[:start], text[end:]
        condition = re.match(r"\W*(?:if|whether)\b", text, re.IGNORECASE)
        if condition:  # whether you have one truck or ten, our 45 trucks are ready
            mains = (own.start() for own in self._own.finditer(before))
            main = next((at for at in mains if before[:at].rstrip().endswith(",")), None)
            condition = condition if main is None else None
            before = before[main:]
        if condition or text.rstrip().endswith("?"):
            return "mentions", "The sentence is a question or a condition."
        since = self._led(before, topic, text[start:end])
        if not since and (
            self._own_name.search(text[start:end]) or _WHAT_BEGAN.match(before)
        ):  # They run 18 Acme stores. What began as one store has grown to 18 stores.
            since = " "
        plain = len(before) <= 160 and (
            _FRAGMENT.fullmatch(before)
            or (
                _FROM_START.match(before)
                and (_FROM_SITES if topic == "locations" else _WITH).search(before)
                and topic != "employees"
            )
            or (topic == "locations" and _SERVING_AT.match(before))
        )
        own_next = self._own.search(after[:80])
        introduced = plain and own_next and not _OTHERS.search(after[: own_next.start()])
        if re.fullmatch(r"\W*with\W*", before, re.IGNORECASE) and _YOU_FIND.match(after):
            introduced = topic == "locations" and bool(_ANY_SITE.search(text[start:end]))
        if not introduced and _WITH_FIRST.match(before) and not _OTHERS.search(before):
            # With over 40 years behind us and 2,600 units under management, we lead the valley.
            wide = topic == "facility_size" or re.fullmatch(
                r"\W*(?:as (?:an?|the) (?:[\w-]+ ){1,5})?with (?:[\w-]+ ){0,5}", before, re.I
            )
            choice = re.match(r"\W*(?:to choose|available|for you|near)", after, re.IGNORECASE)
            gap = r"[^.;]{0,120}?" if wide and not choice else r"[^.;,]{0,40}"
            ours = rf"{gap}(?:, including [^.;]{{1,80}}?)?,\s*(?:{self._own.pattern})"
            introduced = bool(re.match(ours, after, re.I))
        if _ANY_FIRM.match(before) and _SAYS_MORE.search(after):
            return "mentions", _UNCLEAR
        if _NO.search(before[-40:]):
            return "mentions", "The sentence says no or not."
        if _A_PERSON.search(before) and not re.search(rf"\b(?:we|our)\b|{self._name}", text, re.I):
            return "mentions", _FORMER
        if re.search(r"\bincluding\W*$", before, re.IGNORECASE):
            return "mentions", _A_PART
        if topic == "units_managed" and re.search(r"\bisland communit", text[start:end], re.I):
            return "mentions", _A_PLACE  # Rentals throughout all three island communities.
        if topic == "units_managed" and _ONE_HOME.match(before):
            return "mentions", _PART_OF_HOME
        if _NOT_A_COUNT.match(after) or _NO_TOTAL.search(text[start:end]):
            return "mentions", _AT_ONCE
        if topic in ("units_managed", "hotels_managed") and _CARED_FOR.search(before):
            if not re.search(r"\bwe\b", before, re.IGNORECASE):
                return "mentions", _CUSTOMER_SAYS
        if topic == "guest_rooms" and _ALL_OF_THEM.search(before):
            if re.match(r"\W*the (?:hotel|resort|inn)\b", before, re.I) or (
                self._lodging and (self._own.search(before) or re.match(r"\W*all\b", before, re.I))
            ):
                return "stated", None
        serves = re.match(r"\W*to (?:better )?serve you\b", after, re.IGNORECASE)
        if topic == "locations" and serves and not _OTHERS.search(before):
            return "stated", None
        if _OF_THE_BRAND.match(after):
            return "mentions", _NOT_OURS
        ended = _ENDED.search(before)
        # We closed all of our 14 shops on Sunday. They are still there.
        if ended and (
            not ended["shut"] or _FOR_GOOD.match(after) or not _FOR_A_TIME.search(after)
        ):
            return "mentions", _AT_ONCE
        if self._other_has(before) and not _OF_OUR_OWN.match(after):
            return "mentions", _NOT_OURS
        if self._franchise_has.search(before) and _SOME_OF_THEM.search(after):
            return "mentions", _NOT_OURS
        if topic == "units_managed" and _IN_ASSOCIATIONS.search(before):
            return "mentions", _OF_ASSOCIATIONS
        if self._taught.search(before) and topic in _NOT_HELD_THINGS:
            return "mentions", _AT_ONCE
        if (self._at_each(before) or _FOR_EACH.match(after)) and topic != "facility_size":
            return "mentions", _ONE_OF_MANY
        if _OVER_YEARS.match(after):
            return "past", "The sentence is about an earlier time or a total over time."
        if topic == "facility_size" and _PRESENT_HOME.search(before) and _IS_A_PLANT.match(after):
            return "stated", None
        if topic in _SITES | _TO_USE and _BUILT_THEN.match(after):
            return "past", "The sentence is about an earlier time or a total over time."
        if topic == "technicians" and re.fullmatch(r"\W*", before) and _ONE.match(text[start:end]):
            return "mentions", _AT_ONCE  # One plumber for the whole house
        if topic == "trucks" and re.search(r"\bper (?:truck|van)", text[start:end], re.I):
            return "mentions", _AT_ONCE  # one load per truck
        small = re.match(r"\D{0,12}\d{1,2}(?![\d,])", text[start:end])
        if topic == "units_managed" and small and _FEES.search(text) and since != " ":
            return "mentions", _AT_ONCE
        if _I_NOW.search(before) or (_GROWING_FROM.match(before) and self._own.search(after)):
            return "stated", None
        if topic in _TO_USE and _FOR_YOU.match(after) and not _OTHERS.search(before):
            return "stated", None
        if topic == "facility_size" and _THE_PLANT.search(before) and _IS_A_PLANT.match(after):
            return "stated", None
        given = _YOU_GET.search(before)
        if given and topic in _TO_USE and not _THEIRS.search(given["rest"]):
            return "stated", None
        if _ORDERED.match(after) or re.search(
            r"\b(?:reserved|on order)\b|\bdeliver(?:y|ing|ies) (?:in )?20\d\d", after, re.IGNORECASE
        ):
            return "planned", "The sentence is about a plan."
        if topic in ("units_managed", "locations") and _FOUND_NOW.match(after) and since != " ":
            return "mentions", _AT_ONCE
        if topic in ("units_managed", "hotels_managed") and _IN_CARE.match(after):
            if not _OTHERS.search(before) and not _PAST.search(before):
                return "stated", None
        if topic != "units_managed" and (_USUAL.search(since) or _PER_JOB.match(after)):
            return "mentions", "The number may be for one job and not the whole company."
        if topic == "hotels_managed" and re.search(r"\binvested in\W*$", since):
            return "past", "The sentence is about an earlier time or a total over time."
        if (_PAST.search(before) or re.search(r"\b(?:had|were|ran)\W*$", since)) and not (
            _NOW.search(before) or _WHAT_BEGAN.match(before)
        ):
            if _FROM_WHEN.match(before):
                return "mentions", _UNCLEAR
            return "past", "The sentence is about an earlier time or a total over time."
        if self._firm_did.search(before) and not _AS_OF.search(before):
            return "past", "The sentence is about an earlier time or a total over time."
        this_year = datetime.now(UTC).year
        when = re.match(r"[^.;]{0,20}\b(?:in|by) (?:the end of )?((?:19|20)\d\d)\b", after)
        if not when and since and topic in _SITES:
            # Acme manages nine hotels, including the new one in Alton in 2015.
            when = re.match(r".{20,160}\bin ((?:19|20)\d\d)\W*$", after)
        if when and int(when[1]) < this_year:
            return "past", "The sentence is about an earlier time or a total over time."
        if _PLANNED.search(before) or (when and int(when[1]) > this_year):
            return "planned", "The sentence is about a plan."
        # Our 40 trucks deliver every day counts trucks. We wash 40 trucks every day counts work.
        direct = since == " " or (since and re.match(r" on the (?:road|move)\b", after))
        if _OVER_TIME.match(after) and not (direct and _EVERY_DAY.match(after)):
            return "mentions", _AT_ONCE
        if topic == "units_managed" and _BY_OTHERS.search(text[start : end + 80]):
            # We manage 900 homes owned by our clients is what a manager does.
            managed = self._relation(before, text[start:end], "", topic) == "managed"
            if not (managed and _OTHERS_OWN.match(after)):
                return "mentions", _NOT_OURS
        done = _DONE_TO.match(after) or _WORK_DONE.search(since) or _WORK_TOTAL.search(before)
        others = _OTHERS.search(before) or _OTHERS.search(_SERVES_YOU.sub("", after))
        clear = since or introduced
        if done or (not clear and (others or _OTHERS.search(text[start:end]))):
            return "mentions", _NOT_OURS
        if topic == "facility_size" and not clear and not others:
            # Our state of the art, 32,000 sq. ft. plant
            clear = bool(re.search(r"\bour (?:[\w-]+,? ){1,6}$", before, re.IGNORECASE))
        if clear or (plain and len(text.split()) <= (16 if topic in _TO_USE else 12)):
            return "stated", None
        return "mentions", _AT_ONCE if self._own.search(before) else _UNCLEAR

    def _at_each(self, before: str) -> bool:
        """Whether a number is the one of each shop, crew or driver."""
        each = _AT_EACH.search(before)
        if not each:
            return False
        for own in self._own.finditer(before, each.start()):
            ahead, word = before[: own.start()], own[0].lower()
            if _WE_RUN_HAS.match(before, own.start()):
                continue
            if word in ("we", "i") or _NEW_SPEAKER.search(ahead):
                return False
            if word.startswith(("our ", "the ", "this ")) or word == "our":
                if not _PART_OF_IT.search(ahead):
                    return False
        return True

    def _other_has(self, before: str) -> bool:
        """Whether another company is the subject of the verb that holds the next number."""
        kin = self._kin_has.search(before)
        # Example Company and its subsidiaries have one number together.
        if kin and not self._company_first.search(before[: kin.start("who")]):
            return True
        return bool(self._linked_has.search(before))

    def _as_of(self, text: str, start: int, end: int) -> str | None:
        """The day that the clause of a number gives for it, if it is one of a few plain ones."""
        before = text[:start]
        behind = _DATED_BEHIND.match(text, end)
        if behind and not behind["open"] and not self._has.search(before):
            behind = None
        given = self._dated.search(before) or behind
        return _day(given) if given else None

    def _serves(self, text: str, start: int, end: int, topic: Topic) -> tuple[str, str | None]:
        """Whether the company says it serves this many customers, homes or pools now."""
        before, after = text[:start], text[end:]
        if re.match(r"\W*(?:if|whether)\b", text, re.IGNORECASE) or text.rstrip().endswith("?"):
            return "mentions", "The sentence is a question or a condition."
        if _NO.search(before[-40:]):
            return "mentions", "The sentence says no or not."
        if re.search(rf"(?<!our )\bown(?:s|ed)?{_UP_TO_IT}", before, re.IGNORECASE):
            return "mentions", _UNCLEAR  # Our clients own 310 homes
        if self._other_has(before):
            return "mentions", _NOT_OURS
        if _PLANNED.search(before):
            return "planned", "The sentence is about a plan."
        if _EARLIER_WORK.search(before) or _A_PERSON.search(before):
            return "past", "The sentence is about an earlier time or a total over time."
        if re.search(r"\bnetwork of\W+(?:[\w-]+\W+){0,3}$", before, re.IGNORECASE):
            return "mentions", "It counts the members of a network, not customers."
        done = r"\b(?:served|cleaned|helped|serviced|treated|trained|taught|installed|built)\b"
        total = re.match(
            rf"\W*{done}(?! (?:each|every|per|weekly|monthly|a)\b)", after, re.IGNORECASE
        )
        if (
            total
            or re.search(done, before, re.IGNORECASE)
            or re.match(
                r"[^.;]{0,40}\b(?:since|over the years|to date|in the past)\b", after, re.IGNORECASE
            )
        ):
            return "past", "The sentence is about an earlier time or a total over time."
        if re.search(r"\b(?:happy|satisfied)\b", text[start:end], re.IGNORECASE):
            return "mentions", "A count of happy customers is often a total over all years."
        since = next((before[o.end() :] for o in reversed([*self._own.finditer(before)])), None)
        short = len(text.split()) <= 8 and not since
        if short or (
            since is not None
            and len(since) <= 110
            and (_OWN_VERBS[topic].search(since) or _DIRECT.fullmatch(since))
        ):
            return "stated", None
        if not before.strip(" *•-") and re.match(
            rf"(?: \w+)? (?:trust|rely on|choose|count on|depend on) (?:{self._own.pattern})",
            after,
            re.I,
        ):
            return "stated", None
        serving = re.fullmatch(
            r"\W*(?:proudly |now |currently )*"
            r"(?:serving|servicing|trusted by|cleaning|caring for)\W*",
            before,
            re.IGNORECASE,
        )
        return ("stated", None) if serving else ("mentions", _UNCLEAR)

    def _numbers(self, page: _Page, said: _Said) -> None:
        text = said.text
        if not _ANY_NUMBER.search(text):
            return
        for topic in _TOPICS:
            words = _WORDS["numbers"].get(topic)
            if not words or topic not in self.topics:
                continue
            patterns = [_NUMBER_TOPICS[topic], _HYPHENED[topic]]
            patterns += [_GROUPS[topic]] if topic in _GROUPS else []
            patterns += [_CREW] if topic == "employees" else []
            patterns += [_HALVES] if topic == "courts" else []
            shown = self._without_name(text, words)
            for pattern in patterns:
                for found in pattern.finditer(shown):
                    self._count(page, said, topic, words, pattern, found)
            for found in _LOOSE_TOPICS[topic].finditer(text):
                self._loosely(page, said, topic, words, found)

    def _without_name(self, text: str, words: dict[str, str]) -> str:
        """The text with the company's name as one plain word if the name holds what is counted.

        In 80 Acme Shop Locations the shops are a part of the name and the locations are counted.
        Every letter keeps its place.
        """
        counted = re.compile(rf"\b(?:{words['nouns']}|{words['one']})\b", re.IGNORECASE)

        def plain(name: re.Match[str]) -> str:
            # Two Acme Shops are shops of the company.
            follows = counted.match(text, name.end() + 1)
            if not follows or not counted.search(name[0]) or re.search(r"\d", name[0]):
                return name[0]
            return "X" + "x" * (len(name[0]) - 1)

        return self._own_name.sub(plain, text)

    def _needs(
        self, page: _Page, topic: Topic, noun: str, words: dict[str, str], text: str
    ) -> bool:
        """Whether the page leaves open what is counted, such as units of what."""
        if topic == "hotels_managed" and noun.lower() == "properties":
            return not self._lodging
        needs = words.get("needs")
        if noun and re.fullmatch(words.get("loose", "(?!)"), noun, re.IGNORECASE):
            needs = words["needs_loose"]
        if not needs or re.search(needs, text, re.IGNORECASE):
            return False
        if topic == "facility_size":  # a list of plants gives a bare size for each
            return not re.search(r"\b(?:facilit|plant|manufactur)", urlsplit(page.url).path, re.I)
        if topic == "units_managed":
            return not self._letting
        return not (topic == "guest_rooms" and self._lodging)

    def _loosely(
        self, page: _Page, said: _Said, topic: Topic, words: dict[str, str], found: re.Match[str]
    ) -> None:
        if self._needs(page, topic, found["noun"], words, said.text):
            return
        whose = self._serves if topic == "customers_served" else self._whose
        status = whose(said.text, found.start(), found.end(), topic)
        if status[0] == "stated" and self._own.search(said.text):
            amount = None, None, found["loosely"].lower()
            self._add(page, said, topic, status, found.span(), amount, unit=found["unit"])

    def _van_lines(self, page: _Page, said: _Said) -> None:
        """The van line a mover says it is an agent of. Its logo or name alone is a mention."""
        for found in _VAN_LINE.finditer(said.text):
            word = re.sub(r"^Paul ", "", found["line"]).split()[0].lower()
            name = _LINE_NAMES.get(word, " ".join(found["line"].split()))
            initials = "".join(word[0] for word in name.split()).lower()
            if initials == self._label or (
                re.search(self._name, found[0], re.I) and _fits_label(name.split()[0], self._label)
            ):
                continue  # the site of the van line itself
            before, after = said.text[: found.start()], said.text[found.end() :]
            agent = _AGENT_OF.search(before) or _LINE_AGENT.match(after)
            if (
                said.text.rstrip().endswith("?")
                or _NOT_HELD.search(before)
                or _NO.search(before[-40:])
            ):
                status: tuple[str, str | None] = (
                    "mentions",
                    "The sentence does not say who is the agent.",
                )
            elif not agent:
                told = "The sentence does not say that the company is its agent."
                status = "mentions", told
            elif _PAST.search(before[: agent.start()] if agent.re is _AGENT_OF else before):
                status = "past", "The sentence is about an earlier time or a total over time."
            elif self._own.search(said.text) or len(said.text.split()) <= 14:
                status = "stated", None
            else:
                status = "mentions", "The sentence does not say who is the agent."
            self._add(page, said, "van_line_agent", status, found.span(), unit=name)

    def _count(
        self,
        page: _Page,
        said: _Said,
        topic: Topic,
        words: dict[str, str],
        pattern: re.Pattern[str],
        found: re.Match[str],
    ) -> None:
        text, start = said.text, found.start()
        noun = found.groupdict().get("noun") or ""
        unit = text[found.start("unit") : found.end("unit")]
        amount = _amount(found)
        needs = self._needs(page, topic, noun, words, text)
        ahead = text[: found.start("low")]
        if topic == "units_managed" and needs and self._has_units(page, said, found):
            needs = False
        relation = None
        if topic not in _NOT_HELD_THINGS:
            relation = self._relation(ahead, unit, text[found.end("unit") :], topic)
        # We own 300 homes needs no other word. The kind of 300 units or doors stays open.
        unknown = needs and topic == "units_managed" and "owned" in (relation or "")
        if unknown and (_HOMES.search(unit) or (noun.lower() == "properties")):
            unknown = False
            needs = noun.lower() == "properties" and self._lodging
        one = found.groupdict().get("one") and not said.listed
        # Our staff has grown to 45.
        grown = pattern is _GROUPS.get(topic) and " of" not in unit
        if (
            amount is None
            or any(own.start() <= start < own.end() for own in self._own_name.finditer(text))
            or found["low"].startswith("0")  # 01 Weekly Pool Care is a heading
            or (topic == "customers_served" and amount[1] == 1)
            or (one and amount[0] != 1)  # 45 truck drivers
            # 1 Homes is a name. One thing would stand in the singular.
            or (noun and not one and amount[:2] == (1, 1) and not said.listed)
            or (needs and not unknown)
            # 2 spindle machines are one kind of machine, and 1 machine shop is a building.
            or (topic == "machines" and _KIND_OF_MACHINE.search(unit + text[found.end() :][:6]))
            or _LABEL_BEFORE.search(text[:start] if grown else ahead)
            or (found[0].find(")") > 0 > found[0].find("(") and re.search(r"\w \($", ahead))
        ):
            return
        if re.search(r"\d $", ahead) and re.fullmatch(r"\d{3}", found["low"]):
            status: tuple[str, str | None] = ("mentions", _SPLIT)
            self._add(page, said, topic, status, found.span(), unit=unit)
            return
        comparison = _comparison(found, amount[2])
        behind = _BOUND_BEHIND.match(text, found.end())
        if behind and amount[2] == "exact":
            comparison = (
                "at least"
                if behind["more"] or behind["up"]
                else "at most"
                if behind["less"]
                else "about"
            )
            low, high = amount[0], amount[1]
            amount = {
                "at least": (low, None, "at least"),
                "at most": (None, high, "at most or nearly"),
            }.get(comparison, (low, high, "about"))
        if amount[2] == "range" and re.search(r"\b(?:grew|grown|expanded)\b.*\bfrom $", ahead):
            # From 12 to 45 is a change, and 45 is what there is now.
            start, amount = found.start("high"), (amount[1], amount[1], "exact")
            comparison = "exact"
        if grown:
            start = found.start("low")
        whose = self._serves if topic == "customers_served" else self._whose
        status = whose(text, start, found.end(), topic)
        told = _HISTORY.search(re.sub(r"[-_]", " ", urlsplit(page.url).path))
        if told and status[0] == "stated" and topic in _SITES and not _NOW.search(text):
            if _GREW.search(text[:start]):
                status = "past", "The sentence is about an earlier time or a total over time."
            elif self._own_name.search(unit) or (
                not self._own.search(text) and len(text.split()) < 9
            ):
                status = "mentions", "It stands in a history, and the page gives no date beside it."
        if topic == "hotels_managed" and status[0] == "stated" and _OTHER_HOTELS.search(text):
            status = "mentions", _NOT_OURS
        if topic == "employees" and _PART_OF_STAFF.search(text[: found.end()]):
            status = ("mentions", _PART) if status[0] == "stated" else status
        if topic in _SITES and status[0] == "stated" and _ADDED.match(unit):
            status = "mentions", _AT_ONCE
        if status[0] == "stated" and re.search(
            r"\b(?:additional|another|extra) $", text[:start], re.I
        ):
            status = "mentions", _A_PART
        if topic == "units_managed" and status[0] == "stated" and re.match(r"new\b", unit, re.I):
            status = "mentions", _A_PART
        if topic == "aircraft" and status[0] == "stated" and amount[2] == "exact":
            # Our fleet consists of 8 Piper Cherokee aircraft and 5 Navajo Chieftains.
            joined = _MORE_PLANES.match(text, found.end())
            if joined and amount[0] is not None:
                both = amount[0] + int(_number(joined["number"]))
                amount, unit, comparison = (both, both, "exact"), "aircraft", "exact"
        bare = status[0] == "stated" and not self._own.search(text)
        few = topic == "units_managed" and not _CARE_WORDS.search(text) and (amount[0] or 99) < 50
        if bare and few and amount[2] == "exact":
            status, bare = ("mentions", _UNCLEAR), False  # Two Cabins with Hot Tubs
        crew = re.search(r"\b(?:person|man|member) (?:crew|team)", unit, re.IGNORECASE)
        if bare and crew and (amount[1] or 99) < 10:
            status, bare = (
                ("mentions", "The number may be for one job and not the whole company."),
                False,
            )
        if bare and topic in _SITES | {"trucks", "employees"} and amount[:2] == (1, 1):
            status, bare = ("mentions", _UNCLEAR), False  # One Lakeside Hotel, One Ocean Resort
        # A minimum of 10 homes is more often a rule for others than a count.
        rule = re.search(r"minimum|maximum", found["word"] or "", re.IGNORECASE)
        if status[0] == "stated" and rule:
            status, bare = ("mentions", _UNCLEAR), False
        if unknown and status[0] == "stated":
            status, bare = ("mentions", _WHAT_KIND), False
        if status[0] == "stated" and topic == "units_managed" and _FREE_NOW.match(unit):
            status, bare = ("mentions", _AT_ONCE), False
        if status[0] == "stated" and _TOGETHER.search(ahead):
            status, bare = ("brand_total", _WITH_OTHERS), False
        most = re.fullmatch(f"{_CEILING}|{_UNDER}", found["word"] or "", re.IGNORECASE)
        if bare and (most or (amount[2] == "range" and not _LABELLED.fullmatch(said.quote))):
            status = "mentions", _UNCLEAR  # 51-200 employees can be a price plan
        row = self._add(
            page,
            said,
            topic,
            status,
            found.span(),
            amount,
            unit=unit,
            comparison=comparison,
            relation=relation,
            scope=self._scope(ahead, text[found.end() :], topic),
        )
        if row and bare:
            unit = unit.lower().rstrip("s")
            self._bare.setdefault((page.url, topic, unit), []).append(row)

    def _relation(self, before: str, unit: str, after: str, topic: str) -> str | None:
        """owned, managed or leased, if a plain sentence says so of exactly this number."""
        if _THEN_HOLDS.match(after):
            after = ""
        if first := _HOLDS_FIRST.match(before):
            before = first["kept"] + before[first.end() :]
        inside = _HELD_INSIDE.search(unit)
        if inside and re.match(r" by (?!us\b)", after):
            return None
        found = inside or (_ALL_HELD.match(after) if self._has.search(before) else None)
        found = found or self._holds.search(before)
        if not found:
            return None
        how = found["how"] or "managed"
        relation = _relation_of(how, topic)
        if relation in (None, "managed"):
            return relation
        if len(_HOLDING.findall(f"{before} {unit} {after}")) > len(_HOLDING.findall(how)):
            return None
        # We lease 28 trucks to contractors is the other side of a lease.
        if "leased" in str(relation) and re.search(r"\b(?:to|out|for)\b", after):
            return None
        plain = found.re is not self._holds or _PLAIN_END.match(after)
        return relation if plain else None

    def _is_a_place(self, scope: str) -> bool:
        """A team is the one of a place only if the site has an address there, as in Dayton, OH."""
        if not re.fullmatch(_SITE_TEAM, scope):
            return True
        there = re.compile(rf"\b{scope.rpartition(' ')[0]}, [A-Z]{{2}}\b")
        return any(there.search(page.text) for page in self.visit.pages)

    def _scope(self, before: str, after: str, topic: str) -> str | None:
        """The one site, city or state for which the sentence gives its number."""
        site = _ONE_SITE.search(before)
        if site and (topic != "locations" or re.search(r"(?i)\b(?:division|region)", site[0])):
            named = self._own_name.fullmatch(site["scope"].rpartition(" ")[0].rstrip(","))
            if (
                not named
                and self._is_a_place(site["scope"])
                and not self._own.search(before[site.end("scope") :])
            ):
                return site["scope"]
        if topic != "locations" and (at := _AT_SITE.match(after)):
            return f"from {at['scope']}" if at["out"] else at["scope"]
        # In Dayton we have 12 trucks, and so we do at our Dayton shop.
        place = _IN_PLACE_WE.match(before)
        if place:
            does = rf"(?:{self._own.pattern})(?: \w+)?(?: {_ADVERB})* {_HAS_THEM}{_UP_TO_IT}"
            place = place if re.match(does, before[place.end() :], re.IGNORECASE) else None
        if place and place["site"]:
            return place["site"] if topic != "locations" else None
        place = place or _AT_PLACE.match(after)
        if not place or _WHOLE_REGION.search(place["scope"]):
            return None
        return place["scope"].rstrip(".").replace("In ", "in ", 1)

    def _has_units(self, page: _Page, said: _Said, found: re.Match[str]) -> bool:
        """Whether 38,000 Globex homes, or homes beside 160 communities managed, are managed."""
        if not _IN_ALL.match(said.text, found.end()):
            return False
        if _UNITS_HELD.search(said.beside):
            return True
        named = re.match(
            rf"{self._name} (?:\w+ )?\w+$", said.text[slice(*found.span("unit"))], re.I
        )
        return bool(named and _LETS.search(f"{page.title} {page.text}"))

    def _founded(self, page: _Page, said: _Said) -> None:
        text = _DAY.sub("", said.text)
        text = _IN_YEAR.sub(r"\3 \1 \2", _YEAR_FIRST.sub(r"\2 \1", text))
        for found in _FOUNDED.finditer(text):
            status = self._what_was_founded(text, found)
            if self._names_other(page, text, found.end()) or self._of_the_line(text):
                status = "mentions", _NAMES_OTHER
            elif re.match(r"\W*(?:launched|released|introduced)\b", text, re.I) and not (
                self._own.search(text)
            ):
                status = "mentions", _NOT_THE_FIRM  # Launched in 2024, the City Bike Plan
            self._year(page, said, int(found["year"]), status, found.span())
        for found in _ROOTS.finditer(text):
            # With roots dating back to 1939, Globex is a leader.
            leads = re.fullmatch(r"\W*with (?:deep |proud )?", text[: found.start()], re.I)
            own = self._own.search(text[: found.end()])
            own = own or (leads and self._own_clause.match(text, found.end()))
            told = "mentions", "The sentence does not say who was founded."
            self._year(
                page, said, int(found["year"]), ("stated", None) if own else told, found.span()
            )
        for found in _SINCE.finditer(text):
            before, after = text[: found.start()], text[found.end() :]
            short = len(before.split()) <= 5 and len(after.split()) <= 3
            work = _SINCE_WORK.search(before + after) or self._since_then.match(after)
            if found["start"] and not before.strip():
                if self._own_clause.match(after) and not self._program.match(after):
                    self._year(page, said, int(found["year"]), ("stated", None), found.span())
                continue
            # Acme has sponsored the race since its founding in 1980.
            its = (found["start"] or "").lower().startswith("its")
            dated = work or (not its and (short or found["start"]))
            dated = dated or (self._has_been.search(before) and not _DEALER.search(before))
            if _SINCE_OTHER.search(f"{before}since{after[:60]}") or not dated:
                continue
            status = ("stated", None)
            if (
                self._names_other(page, text, found.end())
                or self._of_the_line(text)
                or _RUN_BY.search(before)
            ):
                status = "mentions", _NAMES_OTHER
            elif _OWNERS_SINCE.search(before):
                status = "mentions", _OWNED_SINCE
            elif self._somebody_has(before or after.lstrip(" ,")):
                status = "mentions", _NOT_THE_FIRM
            self._year(page, said, int(found["year"]), status, found.span())
        for found in _SINCE_DECADE.finditer(text):
            before, after = text[: found.start()], text[found.end() :]
            work = _SINCE_WORK.search(before + after) or self._since_then.match(after)
            # Founded in 2001 by a man who had built pools since the 1990s
            work = work if not re.search(r"\b(?:19|20)\d\d\b(?!['\u2019]?s)", text) else None
            if work and not _SINCE_OTHER.search(f"{before}since{after[:60]}"):
                status = ("stated", None)
                if self._somebody_has(before or after.lstrip(" ,")):
                    status = "mentions", _NOT_THE_FIRM
                year = int(found["year"])
                self._add(
                    page,
                    said,
                    "founded",
                    status,
                    found.span(),
                    (year, year + 9, "range"),
                    unit="year",
                )
        for found in _MERGED.finditer(text):
            formed = text[found.end() :]
            own = re.match(
                rf"(?:{self._name}(?! (?-i:[A-Z]))"
                rf"|(?:our|the|this) {_FIRM}(?=[.,;]|$| (?:in|today|now|we|you|known)\b))",
                formed,
                re.I,
            )
            years = list(_NEAR_YEAR.finditer(said.text))
            if own and len(years) == 1:
                self._year(page, said, int(years[0]["year"]), ("stated", None), years[0].span())
        for found in _YEARS.finditer(text):
            amount = _amount(found)
            if amount and "business" in found[0].lower():
                status = self._whose(text, found.start(), found.end(), "founded")
                if self._somebody_has(text[: found.start()]):
                    status = "mentions", _NOT_THE_FIRM
                self._add(
                    page,
                    said,
                    "founded",
                    status,
                    found.span(),
                    amount,
                    unit="years in business",
                    comparison=_comparison(found, amount[2]),
                )
            elif amount and self._for_years.fullmatch(text[: found.start()] + text[found.end() :]):
                status = "mentions", _FOR_YEARS
                self._add(page, said, "founded", status, found.span(), amount, unit="years of work")

    def _somebody_has(self, words: str) -> bool:
        """Whether the words tell what a person or another body has done."""
        found = _HAS_SUBJECT.match(words)
        if not found or re.fullmatch(r"\W*|it|.*\byou", found["who"].strip(), re.I):
            return False
        owners = list(self._own.finditer(found["who"]))
        if not owners:
            return not self._own.search(words)
        since = found["who"][owners[-1].end() :]
        return owners[-1][0].lower() == "our" and not _OUR_FIRM.match(since)

    def _of_the_line(self, text: str) -> bool:
        """Whether the year is that of a van line, as in Atlas has moved families since 1948."""
        line = _SOME_LINE.match(text)
        return bool(line and not self._own.search(text) and _same_words(line[1]) not in self._label)

    def _names_other(self, page: _Page, text: str, end: int) -> bool:
        """Whether the sentence is about a company with another name than the site."""
        found = _NAME_NEXT.match(text, end) or _NAME_FIRST.match(text)
        found = found or _NAME_BEFORE.search(text[:end])
        if not found or _NO_NAME.match(found["name"]) or re.search(self._name, found[0], re.I):
            return False
        if found.end() < end and re.search(r"\bwe\b", text[found.end() : end], re.I):
            return False  # Dayton is our home and we have served it since 1985
        name = found["name"]
        if _LEGAL.match(_same_words(name)):  # Globex, Inc. was founded in 1992
            return False
        if self._is_own_name(name) or _fits_label(name, self._label):
            return False
        self._others.setdefault(page.url, set()).add(name)
        return True

    def _what_was_founded(self, text: str, found: re.Match[str]) -> tuple[str, str | None]:
        before, gap, after = text[: found.start()], found["between"], text[found.end() :]
        other = "mentions", _NOT_THE_FIRM
        if _NOT_FOUNDING.search(before[-60:] + gap) or _THEN_ANOTHER.match(after):
            return other
        if found["verb"].lower() == "opened" and re.search(
            r"(?-i:[A-Z])[\w'\u2019]+, (?-i:[A-Z])[\w ]+$", before
        ):
            return other  # Globex Pharmacy, Mill Road opened in 2024
        charity = _A_CHARITY.match(after)
        if charity and _same_words(charity["name"]) not in self._names:
            return other
        verb = found["verb"].lower()
        if re.match(
            rf"\W*(?:(?:our|the|this|their) (?:[\w-]+ )?{_FIRM}\b|{self._name})", gap, re.I
        ):
            # Globex founded Globex World in 1960 tells the start of another firm.
            return other if self._did_it.search(before) else ("stated", None)
        if verb == "created" and not self._was_created.search(before):
            return other
        if verb == "born" and not self._was_born.search(before):
            return other
        if self._other_has(before):
            return other
        weak = verb in ("created", "started", "opened", "began", "launched", "born")
        how = _STARTED.fullmatch(gap) if weak else _FOUNDED_HOW.match(gap)
        if not how or _PERSON.search(before[-40:]):
            return other
        subject = _FIRST_THE.match(after) if not before.strip() else None
        if subject and not _ORGANISED.search(subject["who"]) and not self._own.search(after):
            return "mentions", _NOT_THE_FIRM
        owners = list(self._own.finditer(before))
        if owners and _THEIRS.search(before[owners[-1].end() :]):
            return "mentions", _NOT_THE_FIRM
        if owners or _COMPANY_WORD.search(before) or _PLAIN.fullmatch(before):
            return "stated", None
        return "mentions", "The sentence does not say who was founded."

    def _year(
        self,
        page: _Page,
        said: _Said,
        year: int,
        status: tuple[str, str | None],
        span: tuple[int, int],
    ) -> None:
        if year <= datetime.now(UTC).year:
            self._add(page, said, "founded", status, span, (year, year, "exact"), unit="year")

    def _standards(self, page: _Page, said: _Said) -> None:
        if not _ANY.search(said.text):
            return
        clauses = _CLAUSE.split(said.text)
        for standard, pattern in _STANDARDS:
            topics = [t for t in standard["topics"] if t in self.topics]
            if not topics:
                continue
            at = 0
            hits: list[tuple[tuple[str, str | None], tuple[int, int], str]] = []
            for clause in clauses:
                start = said.text.find(clause, at)
                at = start + len(clause)
                if not (found := pattern.search(clause)):
                    continue
                span = start + found.start(), start + found.end()
                held = self._held(said, clause, found, standard["name"])
                if held[0] != "mentions" and _CASE_STUDY.search(page.url):
                    held = "mentions", _NOT_OURS  # the page is about a client
                hits.append((held, span, found[0]))
            # We passed our SQF audit and are SQF certified is one row, and the second word counts.
            hits.sort(key=lambda hit: _WORTH.index(hit[0][0]))
            number = _CERTIFICATE_NO.search(said.text)
            for status, span, name in hits:
                for topic in topics:
                    self._add(
                        page,
                        said,
                        topic,
                        status,
                        span,
                        standard=_standard_name(name, standard["name"]),
                        certificate_number=number[1] if number else None,
                    )

    def _held(
        self, said: _Said, clause: str, found: re.Match[str], standard: str
    ) -> tuple[str, str | None]:
        if said.where == "image label":
            return "mentions", "Only the label of a picture or logo names it."
        if said.ticked:
            return _TICKED_AS.get(standard, "certified"), None
        before, after = clause[: found.start()], clause[found.end() :]
        if said.text.rstrip().endswith("?") or re.match(r"\W*(?:if|whether)\b", clause, re.I):
            return "mentions", "The sentence is a question or a condition."
        # Sixty companies use Acme to comply. With Acme we were able to comply.
        if _USERS.search(before) or re.match(
            rf"\W*(?:with|thanks to|using) (?:{self._name}),? (?:we|our)\b", said.text, re.I
        ):
            return "mentions", _NOT_OURS
        # Acme is SOC 2 audited, and that changes how we prepare you. The claim stands before it.
        so_far = said.text[: said.text.find(clause) + len(clause)]
        if _OFFERS_IT.search(so_far) and not self._says_own(before, after):
            return "mentions", _OFFERED_WORK
        joined = _LINKING.match(after)
        behind = joined.end() if joined else 0
        following = _ANY.search(after, behind)
        near = after[: following.start()] if following else after
        if self._for_others(before) or (_DO_IT.match(said.text) and not self._own.search(before)):
            return "mentions", _NOT_OURS
        if _ASKS_YOU.match(said.text) or (_EXPLAINS.match(after) and not self._own.search(before)):
            return "mentions", _NOT_OURS
        earlier = said.text[: max(said.text.find(clause), 0)] + before
        told = self._own.search(earlier)
        if not told and (_THOSE.search(earlier) or _TALKS_ABOUT.search(earlier)):
            return "mentions", _NOT_OURS
        if _NOT_THAT.match(after) or re.search(r"\b(?:discuss|article|blog)\w*\b", before, re.I):
            return "mentions", _NOT_OURS
        if " certified " in found[0].lower() and (told or _BARE.fullmatch(before)):
            return "certified", None  # ISO certified 9001:2015
        if _CMMC_ROLE.match(after) or _CMMC_ROLE.match(found[0] + after):
            return "mentions", "It is a role in the program and no certificate of the company."
        if standard == "PCI DSS" and _AUDITS_IT.match(after):
            return "mentions", "It says that the company audits others by it."
        if re.search(r"\bif (?:your|you|an?|the)\b[^.;]*$", before, re.IGNORECASE):
            return "mentions", "The sentence is a question or a condition."
        # A strategic choice for any organization pursuing CMMC.
        if re.search(
            r"\bfor (?:any|every|an|all|your) (?:[\w-]+ )?" + _THEY + r"\b[^.;]*$", before, re.I
        ):
            return "mentions", _NOT_OURS
        if standard == "CMMC" and _NEXT_LEVEL.search(said.text):
            return "pursuing", None
        this_year = datetime.now(UTC).year
        until = re.search(r"\buntil (?:\w+ )?((?:19|20)\d\d)", near)
        # We could not leave our partners, so we invested in CMMC. The word not is far away.
        near_before = re.split(r"[:;]\s", before)[-1][-50:]
        if (
            _NOT_HELD.search(near_before)
            or _LOST.match(near)
            or (until and (int(until[1]) < this_year or re.search(r"\b(?:was|were)\b", before)))
        ):
            does = re.search(
                r"\b(?:not|n['\u2019]t) (?:\w+ )?"
                r"(?:perform|provide|offer|issue|conduct|get into)\b",
                before,
            )
            if does or (not told and not _STATE.search(clause)):
                return "mentions", _NOT_OURS  # Non-FedRAMP cloud
            return "not_certified", "The sentence says it is not held."
        coming = _COMING.match(after, behind)
        if coming and coming["year"]:
            ahead = int(coming["year"]) - this_year
            coming = coming if ahead > 0 or (ahead == 0 and coming["by"].lower() == "by") else None
        if _PURSUING.search(before[-80:]) or coming:
            # Our team helps organizations document their work while preparing for CMMC.
            since = earlier[[*self._own.finditer(earlier)][-1].end() :] if told else earlier
            if _FOR_THEM.search(since) or (not told and _THOSE.search(said.text)):
                return "mentions", _NOT_OURS  # before pursuing it, contractors should read this
            return "pursuing", None
        state = _STATE.match(after, behind)
        # In ISO 9001 | ITAR registered the word belongs to the last entry alone.
        if state and state["registered"] and "|" in after[: state.start()]:
            state = None
        backward = state is None
        if state is None:
            tail = list(_STATE.finditer(before))
            gap = before[tail[-1].end() :] if tail else ""
            lead = _LEAD.match(gap)
            linked = lead and _LINKING.fullmatch(gap, lead.end())
            # In ISO 9001 certified, AS9100 the word belongs to the standard before it.
            taken = tail and _OWNED_STATE.search(before[: tail[-1].start()])
            state = tail[-1] if tail and linked and not taken else None
        rest = after[state.end() :] if state and not backward else after[behind:]
        # Certification and compliance name a thing. Certified and compliant describe one.
        noun = state is None or not _DESCRIBES.fullmatch(state[0])
        ours = self._holder(said, clause, before, rest, backward and state is not None, noun)
        if not ours and state is None and self._graded(said, standard, before, after, bool(told)):
            return "certified", None
        if state is None and not _ABOUT_OTHERS.search(clause) and not _SUPPORTS.search(clause):
            # Our SQF facility and we run an AS9100 shop speak of the company's own plant.
            place = re.match(rf"\W*(?:[\w-]+ ){{0,2}}?({_PLACE})\b", after, re.I)
            # Our CMMC program is a service for clients, and our SQF program is not.
            sold = place and standard in _SOLD_AS_SERVICE and place[1].lower().startswith("program")
            if told and place and not sold:
                ours = "stated", "The company calls its site by the standard and names no audit."
        if ours:
            return ours
        if state is None:
            return "mentions", "The sentence names it and does not say how the company meets it."
        kind = str(state.lastgroup)
        words = said.text.split()
        alone = not self._own.search(said.text) and not _A_PLANT_HOLDS.search(before)
        named = re.match(r"\W*(?-i:([A-Z][\w'\u2019&-]{3,}))", said.text)
        known = bool(named and self._label.startswith(_same_words(named[1])))
        # GFSI-certified manufacturing facilities are a part of how we work.
        known = known or bool(
            _BARE.fullmatch(before)
            and re.match(
                r"\W*(?:[\w-]+ ){0,2}(?:facilit|plants?\b|baker|warehouses?\b)", rest, re.I
            )
        )
        if (
            alone
            and not known
            and (
                _CALLS_TO.match(said.text)
                or (len(words) > 6 and _A_FULL_SENTENCE.search(said.text))
            )
        ):
            return "mentions", _NOT_OURS
        if re.match(r"\W*(?:organi[sz]ations|contractors|companies|clients|firms)\b", rest, re.I):
            return "mentions", _NOT_OURS
        if kind == "compliant":
            owners = list(self._own.finditer(before))
            loose = re.fullmatch(r"aligned|accordance", state[0], re.IGNORECASE)
            if _SUPPORTS.search(before[owners[-1].end() :] if owners else before) or (
                loose and not owners
            ):
                return "mentions", _NOT_OURS
        if noun and not _HOLDS.search(clause):
            return "mentions", "It is a heading or a name. The company does not say it holds it."
        return kind, None

    def _says_own(self, before: str, after: str) -> bool:
        """Whether a sentence that also offers a service says first that the company meets it."""
        owners = list(self._own.finditer(before))
        since = before[owners[-1].end() :] if owners else before
        if re.search(r"\b(?:mock|simulat\w+|same)\b", since, re.IGNORECASE):
            return False
        if _OFFER_VERB.search(f"we{since}" if owners else since):
            return False
        if owners:
            return bool(_MEETS_IT.search(since))
        return bool(_BARE.fullmatch(before) and _CERTIFIED_NEXT.match(after))

    def _graded(self, said: _Said, standard: str, before: str, after: str, own: bool) -> bool:
        """Whether a level or grade stands behind the standard, as in SQF Level 2."""
        pattern = {"SQF": _GRADED, "BRCGS": _GRADE}.get(standard)
        if standard == "CMMC" and own and _REACHED.search(before):
            return bool(re.match(r"\W*(?:2\.0 )?(?:Level|L) ?[123]\b", after, re.IGNORECASE))
        if not pattern or not pattern.match(after):
            return False
        return own or len(said.text.split()) <= 12 or bool(_A_PLANT_HOLDS.search(said.text))

    def _for_others(self, before: str) -> bool:
        """Whether others want or lack the certificate, as in firms seeking SOC 2 reports."""
        asked = [*_PURSUING.finditer(before), *_NOT_HELD.finditer(before)]
        if not asked:
            return False
        at = min(found.start() for found in asked)
        owners = list(self._own.finditer(before))
        since = before[owners[-1].end() :] if owners else before
        if _ABOUT_OTHERS.search(since) or _THOSE.search(since):
            return True
        led = before[:at].split()
        return not owners and len(led) > 3 and not re.search(_PLACE, before[:at], re.I)

    def _holder(
        self, said: _Said, clause: str, before: str, rest: str, stated_first: bool, named: bool
    ) -> tuple[str, str] | None:
        """Why the certificate is not the company's own, or None if it is."""
        not_ours, unclear = ("mentions", _NOT_OURS), ("mentions", _NOT_ITS_OWN)
        if _CERTIFIED_PERSON.match(rest) or (named and _FOR_SALE.match(rest)):
            return not_ours
        if self._other_has(before):
            return not_ours
        owners = list(self._own.finditer(before))
        if owners and _USED_BY.search(before[: owners[-1].start()]):
            return not_ours
        if _AS_ONE.match(before) and _BARE.fullmatch(before) and self._own.search(rest):
            return None  # as an ISO 9001 certified shop, we serve you
        if not owners and (subject := re.match(r"\W*(?-i:([A-Z][\w'\u2019&-]{3,}))", before)):
            if self._label.startswith(_same_words(subject[1])) and _HAS_IT.search(before):
                return None  # Globex holds it, on the site globexmetals.com
        if not owners and _NO_SUBJECT.match(before):
            earlier = said.text[: said.text.find(clause)]
            owners = list(self._own.finditer(earlier))
            if owners:  # we are SQF certified and are AS9100 certified
                return not_ours if _ABOUT_OTHERS.search(earlier[owners[-1].end() :]) else None
        if not owners:
            if _ABOUT_OTHERS.search(clause) or _THOSE.search(before):
                return not_ours
            elsewhere = not stated_first and _ELSEWHERE.search(before)
            line = re.split(r"[,|\u2022\u00b7:\u2013\u2014-]\s", before)[-1]
            # A certified shop must keep records. Globex, a certified firm, joined us.
            anyone = _ANY_ONE.match(line) and (line != before or _SAYS_MORE.search(rest))
            sold = _GOODS.match(rest) or (named and re.match(r"\W*for\b(?! (?:our|we)\b)", rest))
            if elsewhere or anyone or sold or _SOMEBODY.search(before):
                return unclear
            return None if stated_first or _BARE.fullmatch(line) else unclear
        since = before[owners[-1].end() :]
        own = owners[-1][0].lower()
        if _CERTIFIED_PERSON.match(since) or (own == "our" and _OUR_OTHERS.match(since)):
            return not_ours
        if _ABOUT_OTHERS.search(since) or (not stated_first and _ELSEWHERE.search(since)):
            return not_ours
        if stated_first or _IS_IT.search(since):
            return None
        verb = _HAS_IT.search(since)
        noun = re.match(
            r" (?!(?:and|or|in|by|to|for|since|with|at|from|on|as|is|are|was|has)\b)\w", rest
        )
        if not verb:
            direct = own not in ("we", "us") and _BARE_OWNER.fullmatch(since)
            return None if direct and not _ABOUT_OTHERS.match(rest.strip()) else not_ours
        if noun and not re.match(rf"\W*(?:[\w-]+ ){{0,3}}?{_PLACE}\b", rest, re.IGNORECASE):
            return not_ours  # we have SQF certified valves
        return None

    def _is_own_name(self, name: str) -> bool:
        key, first = _same_words(name), _same_words(name.split()[0])
        starts = (key, first) if len(first) > 3 else (key,)
        return any(own.startswith(starts) or key.startswith(own) for own in self._names)

    def _data(self, page: _Page) -> None:
        """Facts the page states for search engines, such as foundingDate."""
        fields = ("foundingDate", "numberOfEmployees")
        for name, topic in zip(fields, ("founded", "employees"), strict=True):
            items = [i for i in page.data if i.get(name) and topic in self.topics]
            named = {str(i.get("name") or "").strip() for i in items}
            for item in items:
                value, owner = item[name], str(item.get("name") or "").strip()
                line = f'"{name}": {json.dumps(value, ensure_ascii=False)}'
                line = (
                    f'"name": {json.dumps(owner, ensure_ascii=False)}, ' if owner else ""
                ) + line
                own = self._is_own_name(owner) if owner else len(named) == 1
                status = ("stated", None) if own else ("mentions", _OTHER_NAME)
                amount = _year_of(value) if topic == "founded" else _staff_of(value)
                if amount is None and not re.search(r"[1-9]", str(value)):
                    continue  # an empty field or a zero that nobody filled in
                if amount is None:
                    status = "mentions", "The value is not a plain number or range."
                self._add(
                    page,
                    _Said(line[:300], line[:300], "structured data"),
                    topic,
                    status,
                    (0, 1),
                    amount,
                    unit="year" if topic == "founded" else "employees",
                )


def _standard_name(written: str, name: str) -> str:
    """AS9100D and SOC 2 Type II say more than AS9100 and SOC 2."""
    if ")" in written:  # (SOC) 2, Type II
        kind = re.search(r"Type \w+", written, re.IGNORECASE)
        return f"{name} {kind[0]}" if kind else name
    written = re.sub(r" certified\b", "", written, flags=re.IGNORECASE)
    return written if len(written) > len(name) else name


def _year_of(value: object) -> tuple[int | None, int | None, str] | None:
    year = re.match(r"(?:1[7-9]\d\d|20\d\d)\b", str(value))
    return (int(year[0]), int(year[0]), "exact") if year else None


def _staff_of(value: object) -> tuple[int | None, int | None, str] | None:
    """A staff size written as 85, 50-200, 45+ or as a pair of values."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        low, high = value.get("minValue"), value.get("maxValue")
        if low is None and high is None:
            return _staff_of(value.get("value"))
        value = f"{low}-{high}" if None not in (low, high) else f"{low}+" if high is None else high
        if low is None:
            top = _staff_of(value)
            return (None, top[0], "at most or nearly") if top else None
    plain = str(value).replace(",", "").strip()
    sizes = re.fullmatch(
        r"(\d{1,7})(?:\.0)?(?: ?(?:-|\u2013|to) ?(\d{1,7}))? ?(\+)?(?: employees)?", plain
    )
    if not sizes:
        return None
    first, last = int(sizes[1]), int(sizes[2] or sizes[1])
    if sizes[3]:
        return first, None, "at least"
    return (first, last, "exact" if first == last else "range") if 0 < first <= last else None


# --- the provider


def _not_read(visit: _Visit) -> str:
    """One sentence that says why the site or some pages were not read."""
    reason = _REASONS.get(visit.reason or "", "")
    if visit.status == "moved":
        return (
            f"{visit.domain} leads to {visit.moved_to}, a site with another name, which was not "
            "read. The company may have a new name, a new owner or a place in a larger "
            "organisation. Ask again with that site if it is right, and check whose facts it gives."
        )
    if visit.reason and visit.pages:
        return f"Only a part of the home page was read because {reason}. A miss proves nothing."
    if visit.reason:
        return f"The home page was not read because {reason}. This says nothing about the company."
    left = [row for row in visit.unread if row["reason"] not in _SETTLED]
    causes = dict.fromkeys(_REASONS[str(row["reason"])] for row in left)
    return (
        f"Some pages that may hold the answer were not read because {', '.join(causes)}: "
        f"{', '.join(str(row['url']) for row in left[:3])}{' and more' if len(left) > 3 else ''}."
    )


def _others_left(visit: _Visit) -> str:
    """A sentence that names pages whose name fits no question and that were not read."""
    left = visit.others
    pages = "page of the site is" if len(left) == 1 else "pages of the site are"
    return (
        f"{len(left)} more {pages} linked and not read, such as {', '.join(left[:4])}. A fact can "
        "stand there too. Pass a page in pages to read it."
    )


def _followed(visit: _Visit) -> str:
    """A sentence about a redirect to another domain of the same name."""
    note = f"{visit.domain} leads to {visit.moved_to}, and that site was read."
    if urlsplit(visit.moved_to or "").path.strip("/").lower() not in ("", "home", "index", "en"):
        note += (
            " It leads to one page inside that site, so the company may be a branch or a part of a "
            "larger organisation, and the numbers can be totals of the whole."
        )
    return note


# Counts of which a company has one. A shop with 4 mills and 6 mills in a list has both.
_ONE_TRUTH = frozenset(
    {
        "units_managed",
        "trucks",
        "locations",
        "technicians",
        "employees",
        "founded",
        "hotels_managed",
        "guest_rooms",
    }
)


def _bounds(row: dict[str, Any]) -> tuple[float, float]:
    """The numbers that a statement allows. More than 100 allows 140 and not 400."""
    low, high = row["low"], row["high"]
    if row["bound"] == "at least":
        return low, low * 1.5
    if row["bound"] == "at most or nearly":
        return high * 0.8, high
    if row["bound"] == "about":
        return low * 0.85, high * 1.15
    return low, high if high is not None else low * 1.5


def _noun(row: dict[str, Any]) -> str:
    """What a row counts. 14 units under management and 8 rental units are both units."""
    unit = re.sub(r" (?:under management|managed|owned)$", "", str(row["unit"] or "").lower())
    return unit.split()[-1].rstrip("s") if unit else ""


_PART_RELATIONS = frozenset({"owned", "leased", "owned and managed", "owned and leased"})


def _where(row: dict[str, Any]) -> frozenset[str]:
    """The words of a scope. Dayton branch and branch in Dayton are one place."""
    words = re.findall(r"[^\W_]+", str(row["scope"] or "").casefold())
    return frozenset(words) - {"in", "the", "at", "from", "across", "throughout", "around", "and"}


def _conflict(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Whether two statements about one thing cannot both be true."""
    if (one["page_url"], one["quote"]) == (other["page_url"], other["quote"]):
        return False  # We own 8 stores and franchise 40 is one statement.
    first, second = one["relation"], other["relation"]
    (low, high), (least, most) = _bounds(one), _bounds(other)
    if first != second and {first, second} <= {"owned", "managed", "leased"}:
        return False  # It owns 300 homes and manages 900 for others.
    here, there = _where(one), _where(other)
    if here != there:
        if here and there:
            return False  # The Dayton shop has 12 trucks and the Columbus shop has 40.
        # One site is a part of the company, so only a larger number there is wrong.
        return low > most if here else least > high
    if first != second:
        # What it owns or leases is a part of what it has.
        high = math.inf if first in _PART_RELATIONS else high
        most = math.inf if second in _PART_RELATIONS else most
    return max(low, least) > min(high, most)


def _disagreements(topics: Iterable[str], rows: list[dict[str, Any]]) -> list[dict[str, JsonValue]]:
    """Statements about one thing that cannot all be true, with the page of each."""
    out: list[dict[str, JsonValue]] = []
    for topic in topics:
        # The whole company first, then each site that two sentences speak of.
        kinds: dict[tuple[str, frozenset[str]], list[dict[str, Any]]] = {}
        for row in rows:
            place = _where(row)
            told = row["status"] == "stated" or (row["status"] == "part" and place)
            if topic not in _ONE_TRUTH or row["topic"] != topic or not told:
                continue
            if row["low"] is not None or row["high"] is not None:
                for key in dict.fromkeys((frozenset[str](), place)):
                    kinds.setdefault((_noun(row), key), []).append(row)
        for (_, place), held in kinds.items():
            told_rows = [
                row
                for row in held
                if any(
                    _conflict(row, other)
                    for other in held
                    if place or not (_where(row) and _where(other))
                )
            ]
            if not told_rows:
                continue
            seen: dict[object, dict[str, JsonValue]] = {}
            for row in told_rows:
                keys = (
                    "low high bound comparison unit relation scope as_of quote page_url page_date"
                )
                seen.setdefault((row["low"], row["high"]), {k: row[k] for k in keys.split()})
            statements: list[JsonValue] = [*seen.values()]
            days = [row["as_of"] for row in told_rows]
            out.append(
                {
                    "topic": topic,
                    # Null if the statements are about the whole company.
                    "scope": told_rows[0]["scope"] if place else None,
                    "statements": statements[:6],
                    # As of 2024 it had 14 and as of 2026 it has 8. Both can be true.
                    "dates_differ": all(days) and len(set(days)) > 1,
                }
            )
    return out


_SHOWN_WITH_A_CLAIM = (
    "status status_reason low high bound comparison unit relation scope as_of standard quote "
    "found_in page_date"
).split()


def _others(row: dict[str, Any], split: list[dict[str, JsonValue]]) -> list[JsonValue]:
    """The other values that the site gives for the same thing, each with its page."""
    keys = ("low", "high", "comparison", "unit", "as_of", "page_url", "page_date")
    out: list[JsonValue] = []
    for found in split:
        told = cast("list[dict[str, Any]]", found["statements"])
        mine = [
            t
            for t in told
            if (t["low"], t["high"], _noun(t), _where(t))
            == (row["low"], row["high"], _noun(row), _where(row))
        ]
        if found["topic"] == row["topic"] and row["status"] in ("stated", "part") and mine:
            out += [{k: t[k] for k in keys} for t in told if t not in mine]
    return out


def _disagrees(found: dict[str, JsonValue]) -> str:
    rows = cast("list[dict[str, Any]]", found["statements"])
    year = found["topic"] == "founded"
    numbers = [row["low"] if row["low"] is not None else row["high"] for row in rows]
    values = " and ".join(str(n) if year else f"{n:,}" for n in numbers)
    more = "A year after since can be the start in one area or trade. " if year else ""
    where = f" ({found['scope']})" if found["scope"] else ""
    if found["dates_differ"]:
        more = "The sentences give different dates in as_of, so the number may have changed. "
    return (
        f"The site disagrees with itself about {found['topic']}{where}: it says {values}. "
        f"{more}Give all of them. disagreements holds the sentence and page of each."
    )


def _differs(topic: str, rows: list[dict[str, Any]]) -> str | None:
    """A note if the site states different numbers of the same thing."""
    counts: dict[str, dict[int, None]] = {}
    for row in rows:
        number = row["low"] if row["low"] is not None else row["high"]
        if row["topic"] == topic and row["status"] == "stated" and number is not None:
            counts.setdefault(_noun(row), {})[number] = None
    several = next((list(c) for c in counts.values() if len(c) > 1), None)
    if not several:
        return None
    numbers = ", ".join(f"{n:,}" if topic != "founded" else str(n) for n in several[:6])
    return (
        f"The site states several numbers for {topic}: {numbers}. They can count different things, "
        "or a page can be out of date, so read the quotes."
    )


_MOST_SENTENCES = 6
_SERVICE_PAGES = (
    "services?|what we do|solutions|capabilities|programs?|products|industries|equipment|fleet"
)


def _topics_of(asked: list[str]) -> list[Topic]:
    """The topics that words such as guest rooms or SQF belong to."""
    found: list[Topic] = []
    for topic in _TOPICS:
        words = _WORDS["numbers"].get(topic)
        for text in asked:
            fits = (
                re.fullmatch(rf"(?:{words['nouns']}|{words['one']})", text, re.IGNORECASE)
                if words
                else any(topic in s["topics"] and pattern.search(text) for s, pattern in _STANDARDS)
            )
            if fits and topic not in found:
                found.append(topic)
    return found


def _word_pattern(words: str) -> str:
    """The words side by side, with any mark between them, in singular or plural."""
    parts = []
    # AS9100 is also written AS 9100, and AS9100D or SQF2 name a version of it.
    for word in re.findall(r"[^\W\d_]+|\d+", words.casefold()):
        if found := re.fullmatch(r"(\w{3,})(?:y|ies)", word):
            parts.append(rf"{found[1]}(?:y|ies)")
            continue
        stem = re.sub(r"(?<=[^\Ws]{3})s$", "", word)
        parts.append(rf"{re.escape(stem)}(?:s|es)?" if len(stem) > 2 else re.escape(word))
    pattern = r"[\W_]{0,3}".join(parts)
    if re.search(r"[a-z]\W?\d{4,}$", words, re.IGNORECASE):
        pattern += r"(?:(?:[ -]?rev(?:ision|\.)?)?[ -]?[a-h]\b)?"
    return pattern


def _sentences_with(visit: _Visit, asked: list[str]) -> dict[str, list[dict[str, JsonValue]]]:
    """Each sentence, heading or link of the pages that holds the asked words, best first."""
    out: dict[str, list[dict[str, JsonValue]]] = {}
    for words in asked:
        test = re.compile(rf"(?<!\w)(?:{_word_pattern(words)})(?!\w)", re.IGNORECASE)
        rows: dict[str, dict[str, JsonValue]] = {}
        for page in visit.pages:
            for said in page.said:
                if (hit := test.search(said.quote)) and said.quote.casefold() not in rows:
                    start = max(0, hit.start() - 300)
                    rows[said.quote.casefold()] = {
                        "looked_for": words,
                        "quote": said.quote[start : hit.end() + 300],
                        "quote_is_cut": start > 0 or hit.end() + 300 < len(said.quote),
                        "found_in": said.where,
                        "page_url": page.url,
                        "read_at": visit.read_at,
                    }
            # A link to myfbo.com names a product that no sentence of the page does.
            joined = "".join(re.findall(r"[^\W_]+", words.casefold()))
            for link in page.links:
                host = _host_of(link.url)
                if joined in re.sub(r"[-.]", "", host) and not host.endswith(visit.domain):
                    rows.setdefault(
                        f"link to {host}",
                        {
                            "looked_for": words,
                            "quote": f"{link.text or 'A link'} leads to {link.url}"[:600],
                            "quote_is_cut": False,
                            "found_in": "link address",
                            "page_url": page.url,
                            "read_at": visit.read_at,
                        },
                    )
        # A whole sentence says more than a menu label.
        out[words] = sorted(rows.values(), key=lambda row: len(str(row["quote"]).split()) < 6)
    return out


class CompanySitesAdapter(SourceAdapter):
    provider_id = "company-site"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._refused: dict[str, tuple[float, _Visit]] = {}
        self._shut: dict[str, tuple[float, str]] = {}
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Company website reader",
            description=(
                "Reads up to six pages of one company's public website for the industry software "
                "it links to and for what the company says about its units, trucks, sites, staff, "
                "machines and certificates. Counts a listed fleet or machine list, names the pages "
                "it left out and shows where a site disagrees with itself."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license=_LICENSE,
            attribution="The company's own public website",
            capabilities=(
                CapabilityDescriptor(
                    id="site.software",
                    summary=(
                        "What software does this company use for its tenant portal, online "
                        "booking, quotes, payments or showings, judging by its website links?"
                    ),
                    input_model=SoftwareInput,
                ),
                CapabilityDescriptor(
                    id="claims.read",
                    summary=(
                        "How many units, trucks, locations, technicians, employees, machines, "
                        "service bays, aircraft, courts, customers, hotels or guest rooms does "
                        "this company say it has, how large is its plant, for which van line is it "
                        "an agent, when was it founded, is it SQF, AS9100, ISO or "
                        "SOC 2 certified, and does "
                        "its site mention a given service, in its own words?"
                    ),
                    input_model=ClaimsInput,
                ),
                CapabilityDescriptor(
                    id="software.signatures",
                    summary=(
                        "Which property management, vacation rental, hotel, moving, field service, "
                        "truck repair, gym, club, pilot school, flooring, boat rental and "
                        "restaurant software and which payment pages can be spotted on a company "
                        "website, and which cannot?"
                    ),
                    input_model=SignaturesInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"site.software", "claims.read", "software.signatures"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, SoftwareInput) and capability_id == "site.software":
            return await self._site_software(options)
        if isinstance(options, ClaimsInput) and capability_id == "claims.read":
            return await self._claims(options)
        if isinstance(options, SignaturesInput) and capability_id == "software.signatures":
            return self._signatures(options)
        raise InvalidOptions(f"Unknown request for {self.provider_id}")

    async def _visit(
        self,
        domain: str,
        groups: dict[str, tuple[int, str]],
        max_pages: int,
        sentences: bool,
        first: Iterable[str] = (),
        trust: bool = False,
    ) -> _Visit:
        root = domain.removeprefix("www.")
        now = time.monotonic()
        self._refused = {k: v for k, v in self._refused.items() if now - v[0] < _REMEMBER_REFUSAL}
        self._shut = {k: v for k, v in self._shut.items() if now - v[0] < _REMEMBER_REFUSAL}
        if root in self._refused:
            note_held(datetime.fromisoformat(self._refused[root][1].read_at))
            return self._refused[root][1]
        reader = _Reader(self._http, domain, sentences, self._shut)
        visit = await reader.read(groups, max_pages, first, trust)
        if visit.status == "unreachable":
            extra = " Ask again later." if visit.reason == "wait" else ""
            if visit.reason in ("tls", "connection_failed"):
                extra = (
                    " A site that works only at an http address without encryption fails in the "
                    "same way, because only https addresses are opened."
                )
            # A rule of this network stays until somebody changes it. The other faults can pass.
            kind = NetworkRefused if visit.reason == "network_blocked" else UpstreamError
            raise kind(
                f"{domain} could not be read because {_REASONS[str(visit.reason)]}. This says "
                f"nothing about the company.{extra}",
                details={"domain": domain, "reason": visit.reason},
                upstream_status=visit.http_status,
            )
        if visit.status == "refused":
            self._refused[root] = (now, visit)
        return visit

    def _about(self, visit: _Visit, status: str) -> dict[str, JsonValue]:
        return {
            "domain": visit.domain,
            "status": status,
            "reason": visit.reason,
            "site_url": visit.pages[0].url if visit.pages else None,
            "moved_to": visit.moved_to,
            "read_at": visit.read_at,
            # A fact can stand on any page of a site, so one linked page that is left counts.
            "all_relevant_pages_read": not (visit.reason or visit.relevant_unread or visit.others),
        }

    def _pages(self, visit: _Visit) -> dict[str, JsonValue]:
        return {
            "pages_read": [{"url": p.url, "title": p.title or None} for p in visit.pages],
            "pages_not_read": [*visit.unread[:20]],
            "pages_not_read_total": len(visit.unread),
            "other_pages_not_read": [*visit.others[:20]],
            "other_pages_not_read_total": len(visit.others),
        }

    def _result(
        self, visit: _Visit, data: dict[str, JsonValue], primitives: list[Primitive]
    ) -> AdapterResult:
        if not primitives:
            primitives = [self._read_status(visit, str(data["status"]))]
        for row in visit.unread:
            if row["reason"] in _NOT_NOW:
                note_unread(barred=row["reason"] == "network_blocked")
        return AdapterResult(
            data=data,
            source_urls=list(dict.fromkeys(p.url for p in visit.pages)) or [visit.address],
            upstream_status=visit.http_status or 200,
            primitives=primitives,
            partial=any(row["reason"] in _NOT_NOW for row in visit.unread),
        )

    def _read_status(
        self, visit: _Visit, status: str, title: str = "", url: str | None = None
    ) -> Observation:
        """The one record of an answer without a finding. It tells how the read ended, so neither
        its title nor its value may be quoted as words of the site."""
        return self._observation(
            visit,
            "status",
            title or f"Pergamon's read of {visit.domain} ended as {status}. Not a quote.",
            status,
            url,
            {"read_status_only": True} | ({"reason": visit.reason} if visit.reason else {}),
        )

    def _observation(
        self,
        visit: _Visit,
        key: str,
        title: str,
        value: JsonValue,
        url: str | None,
        facts: dict[str, JsonValue],
        unit: str | None = None,
    ) -> Observation:
        return Observation(
            id=f"{self.provider_id}:{visit.domain}:{key}",
            provider=self.provider_id,
            title=title,
            metric=key.split(":")[0],
            value=value,
            unit=unit,
            observed_at=datetime.fromisoformat(visit.read_at),
            url=url or (visit.pages[0].url if visit.pages else visit.address),
            identifiers={"domain": visit.domain},
            dimensions=facts,
        )

    async def _site_software(self, options: SoftwareInput) -> AdapterResult:
        wanted, missing, beside = _pick(
            options.product, None if options.product else options.category
        )
        if options.product and not wanted:
            why = (
                f"{missing[0]['product']}: {missing[0]['why']}" if missing else "It is not listed."
            )
            if beside:
                names = ", ".join(p["product"] for p in beside)
                why += f" Its vendor also makes {names}, which can be recognised by that name."
            visit = _Visit(options.domain)
            return AdapterResult(
                data={
                    "domain": options.domain,
                    "status": "not_covered",
                    "products": None,
                    "notes": [
                        f"{options.product} cannot be recognised from a website. {why} "
                        "The site was not visited. claims.read with look_for set to the product "
                        "name finds sentences and links that name it."
                    ],
                },
                source_urls=[self.descriptor.homepage],
                primitives=[
                    self._read_status(
                        visit,
                        "not_covered",
                        f"{options.product} is not covered",
                        self.descriptor.homepage,
                    )
                ],
            )
        groups = {
            name: (_PAGE_SCORES[name], pattern)
            for name, pattern in _WORDS["software_pages"].items()
        }
        visit = await self._visit(options.domain, groups, options.max_pages, False)
        followed = visit.moved_to if visit.pages and visit.status != "moved" else None
        found = _software(visit, wanted, _host_of(followed or options.domain).removeprefix("www."))
        products = cast("list[dict[str, Any]]", found["products"])
        links = cast("list[dict[str, Any]]", found["unrecognised_links"])
        possible = dict.fromkeys(r["possible_product"] for r in links if r["possible_product"])
        status = (
            "found"
            if products
            else visit.status
            if visit.reason
            else "possible_sign"
            if possible
            else "partly_read"
            if visit.relevant_unread
            else "no_sign_found"
        )
        notes = [_CANNOT_PROVE]
        if visit.reason or visit.relevant_unread:
            notes.insert(0, _not_read(visit))
        if followed:
            notes.append(_followed(visit))
        if status == "no_sign_found":
            notes.insert(
                0,
                "The home page and the login, booking and payment pages it offers on the same "
                f"host were read. Products looked for: {len(wanted)}. None is linked.",
            )
            if missing or not options.product:
                notes.append("software.signatures lists the products that cannot be recognised.")
        if possible:
            notes.insert(
                0,
                f"A possible sign of {', '.join(possible)} exists. A link leads to a customer "
                "address of the vendor that is on no list. Open the link to check it.",
            )
        if found["more_than_one_system"]:
            notes.append(
                "The site links to more than one main system of the same kind. One may be old or "
                "belong to a partner."
            )
        if any(len(p["accounts"]) > 2 for p in products):
            notes.append(
                "The site links to several accounts of one product. Some may belong to partners, "
                "members or single properties."
            )
        if found["unrecognised_links"]:
            notes.append(
                "unrecognised_links are outside login, booking, payment or form pages that fit no "
                "known product address. Open one to see the vendor."
            )
        if found["unrecognised_scripts"]:
            notes.append(
                "unrecognised_scripts are outside programs on a page whose login, booking or "
                "payment button has no address of its own. One of them may be the system behind "
                "the button, or only a chat or statistics tool."
            )
        if found["own_products_ignored"]:
            notes.append(
                "This site belongs to the vendor, so links to its own product are ignored."
            )
        data: dict[str, JsonValue] = {
            **self._about(visit, status),
            **found,
            "products": [*products] if products or not visit.reason else None,
            "products_looked_for": len(wanted),
            "product_names_looked_for": [p["product"] for p in wanted] if options.product else None,
            **self._pages(visit),
            "notes": [*notes],
        }
        primitives: list[Primitive] = [
            self._observation(
                visit,
                f"site_software:{_same_words(p['product'])}",
                f"{visit.domain} links to {p['product']}",
                p["product"],
                p["page_url"],
                {k: p[k] for k in ("category", "role", "account", "evidence_url", "confidence")},
            )
            for p in products
        ]
        return self._result(visit, data, primitives)

    async def _claims(self, options: ClaimsInput) -> AdapterResult:
        every = not options.topics and not options.look_for
        topics = [t for t in _TOPICS if t in options.topics or every]
        pages = {k: v["pages"] for k, v in _WORDS["numbers"].items()} | _WORDS["standard_pages"]
        score = 5 if len(topics) <= 3 else 4
        groups: dict[str, tuple[int, str]] = {
            topic: (score, pages[topic]) for topic in topics if topic in pages
        }
        more = {t: _WORDS["more_pages"][t] for t in topics if t in _WORDS["more_pages"]}
        if options.look_for:
            asked = "|".join(_word_pattern(words) for words in options.look_for)
            groups["look_for"] = (8, asked)
            groups["services"] = (4, _SERVICE_PAGES)
            # A question for SQF is answered on the page about food safety.
            for topic in _topics_of(options.look_for):
                groups.setdefault(topic, (5, pages[topic]))
                more.setdefault(topic, _WORDS["more_pages"][topic])
        groups |= {f"{topic}_more": (score - 2, pattern) for topic, pattern in more.items()}
        groups |= {f"{t}_too": (3, p) for t, p in _WORDS["plant_pages"].items() if t in topics}
        groups["about"] = (4, _WORDS["about_pages"])
        if "units_managed" in topics:
            groups["home_list"] = (4, _WORDS["home_list_pages"])
        if "van_line_agent" in topics:
            groups["van_line_agent"] = (3, _WORDS["moving_pages"])
        trust = "security_compliance" in {*topics, *_topics_of(options.look_for)}
        visit = await self._visit(
            options.domain, groups, options.max_pages, True, options.pages, trust
        )
        followed = visit.moved_to if visit.pages and visit.status != "moved" else None
        root = _host_of(followed or options.domain).removeprefix("www.")
        claims = _Claims(visit, root, topics)
        rows = await asyncio.to_thread(claims.run)
        shown = claims.best(options.limit)
        words_found = _sentences_with(visit, options.look_for)
        stated = {row["topic"] for row in rows if row["status"] != "mentions"}
        # Rows are sorted best first, so the last one set is the best of its topic.
        best = {r["topic"]: str(r["status"]) for r in reversed(rows)}
        silent = "not_read" if visit.reason else "not_stated_on_pages_read"
        status = (
            "found"
            if stated or any(words_found.values())
            else visit.status
            if visit.reason
            else "partly_read"
            if visit.relevant_unread
            else "no_statement_found"
        )
        notes = [_CLAIM_NOTE]
        if visit.reason or visit.relevant_unread:
            notes.insert(0, _not_read(visit))
        if visit.others:
            notes.insert(1 if notes[0] != _CLAIM_NOTE else 0, _others_left(visit))
        if followed:
            notes.append(_followed(visit))
        split = _disagreements(topics, rows)
        notes += [_disagrees(found) for found in split]
        for topic in topics:
            differs = _differs(topic, rows)
            if differs and topic not in [found["topic"] for found in split]:
                notes.append(differs)
        if claims.lists:
            notes.append(
                "lists holds what a page lists one by one. The count was made from the list. The "
                "company does not state it, and the list can be old or leave something out."
            )
        if any(row["status"] == "mentions" for row in rows):
            notes.append("A row marked mentions is not a statement of the company about itself.")
        if any(row["status"] == "listed" for row in rows):
            notes.append(
                "A row marked listed is a total of the site's own search and not a statement. A "
                "page for one place or kind of home shows only a part of them."
            )
        if any(row["status"] == "types_only" for row in rows):
            notes.append(
                "A row marked types_only names kinds of aircraft. It gives no number of aircraft."
            )
        if any(row["found_in"] == "animated counter" for row in rows):
            notes.append("An animated counter shows its number only after a script has run.")
        if options.look_for:
            notes.append(
                "sentences hold the words you asked for. A page can name a service it does not "
                "offer or a client that does, so read the sentence. No sentence does not prove "
                "that the company lacks it, because other words may say it."
            )
        if claims.left_out:
            notes.append(f"{claims.left_out} more mentions of the same standards are left out.")
        if len(rows) > options.limit:
            notes.append(
                f"{len(rows)} sentences were found and {options.limit} are shown, statements first."
            )
        data: dict[str, JsonValue] = {
            **self._about(visit, status),
            "topics": {t: best.get(t, silent) for t in topics},
            "claims": [*shown] if rows or not visit.reason else None,
            "claims_total": len(rows),
            "disagreements": [*split],
            "lists": [*claims.lists],
            **(
                {
                    "look_for": {
                        words: len(found) if found else silent.replace("stated", "found")
                        for words, found in words_found.items()
                    },
                    "sentences": [
                        row for found in words_found.values() for row in found[:_MOST_SENTENCES]
                    ],
                }
                if options.look_for
                else {}
            ),
            **self._pages(visit),
            "notes": [*notes],
        }
        primitives: list[Primitive] = [
            self._observation(
                visit,
                f"{row['topic']}:{number}",
                f"{visit.domain}: {row['quote']}"[:300],
                row["low"] if row["low"] is not None else row["high"] or row["standard"],
                row["page_url"],
                {k: row[k] for k in _SHOWN_WITH_A_CLAIM}
                | ({"disagrees_with": others} if (others := _others(row, split)) else {}),
                row["unit"],
            )
            for number, row in enumerate(shown, 1)
            if row["status"] != "mentions"
        ]
        primitives += [
            self._observation(
                visit,
                f"look_for:{_same_words(words)}:{number}",
                f"{visit.domain}: {row['quote']}"[:300],
                words,
                str(row["page_url"]),
                {"quote": row["quote"], "found_in": row["found_in"]},
            )
            for words, found in words_found.items()
            for number, row in enumerate(found[:_MOST_SENTENCES], 1)
        ]
        return self._result(visit, data, primitives)

    def _signatures(self, options: SignaturesInput) -> AdapterResult:
        known, missing, beside = _pick(options.query, options.category, partial=True)
        rows: list[dict[str, Any]] = [
            {
                "product": p["product"],
                "recognised": True,
                "vendor": p["vendor"],
                "category": p["category"],
                "role": p["role"],
                "addresses": [
                    " or ".join(rule["host"] + path for path in rule.get("paths", [""]))
                    for rule in p["rules"]
                ],
                "confidence": p["confidence"],
                "proof": p["proof"],
                "caution": p["caution"],
            }
            for p in [*known, *beside]
        ]
        rows += [
            {
                "product": m["product"],
                "recognised": False,
                "category": m["category"],
                "caution": m["why"],
            }
            for m in missing
        ]
        status = "covered" if known else "not_covered"
        notes = [f"The addresses were checked on {_SIGNS['checked']} and vendors change them."]
        if beside:
            names = ", ".join(p["product"] for p in beside)
            notes.insert(0, f"From the same vendor, and not its main system: {names}.")
        if not rows:
            notes.insert(
                0, "No product of that name is on the list, so a site read cannot find it."
            )
        elif not known:
            notes.insert(0, "These products leave no known sign, so a site read cannot find them.")
        homepage = self.descriptor.homepage
        shown = rows[: options.limit]
        if len(rows) > len(shown):
            notes.append(f"{len(rows)} products fit and {len(shown)} are shown.")
        return AdapterResult(
            data={
                "status": status,
                "recognised_total": len(known),
                "not_recognised_total": len(missing),
                "products": [*shown],
                "notes": [*notes],
            },
            source_urls=[homepage],
            license="Pergamon's own list, under the license of the project",
            attribution="Pergamon, from vendor help pages and public sign-in pages",
            primitives=[
                Entity(
                    id=f"{self.provider_id}:software:{_same_words(row['product'])}",
                    provider=self.provider_id,
                    title=row["product"],
                    name=row["product"],
                    entity_type="software_product",
                    summary=row["caution"],
                    url=homepage,
                    labels=[
                        row["category"],
                        "recognised" if row["recognised"] else "not_recognised",
                    ],
                )
                for row in shown
            ],
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CompanySitesAdapter(http)]
