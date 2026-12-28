"""WordPress plugins and the software makers behind them, from the WordPress.org directory API.

The API gives three kinds of list, and each has a quirk that the answers must state.

A word search ranks by relevance and mostly leaves out plugins that have gone years without an
update. A tag list holds those too, roughly biggest first, but plugins with equal installs can
change places between two pages, so one is repeated and another is lost. An author list also holds
plugins that the account only contributed to, so ownership is checked against each row's profile.

The API ignores a tag sent with a browse list, and an author sent with words. Those pairs are never
sent. The words are compared here instead.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from difflib import get_close_matches
from html import unescape
from itertools import pairwise
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_unread
from pergamon.primitives import Organization, Primitive, Product
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.directories import company_site
from pergamon.providers.utils import as_list, as_object, identified, named_after

HOST = "api.wordpress.org"
_PLUGINS = f"https://{HOST}/plugins/info/1.2/"
_THEMES = f"https://{HOST}/themes/info/1.2/"
_STATS = f"https://{HOST}/stats/plugin/1.0/"
_PROFILE = "https://profiles.wordpress.org/"
_TIMEOUT_SECONDS = 30.0
_KEPT_SECONDS = 1_800
_KEPT_PAGES = 80
_WORD_PAGE, _WORD_PAGES = 100, 5
_LIST_PAGE, _LIST_PAGES = 250, 4
_WORD_CEILING = 10_000  # A word search never reports more matches than this.
_TREND_DAYS = 28
_STALE_DAYS = 730
_HELPED = 50
_LICENSE = (
    "No terms of use or license for the data were found. api.wordpress.org/robots.txt says "
    "'User-agent: * Disallow: /'. The API answers a bare call with a link to its public 'API "
    "Docs'. Listing text belongs to each plugin maker. Keep requests few."
)

Facts = dict[str, Any]
Row = dict[str, Any]
BusinessModel = Literal["commercial", "community", "canonical", "not_stated"]

_INSTALLS_NOTE = (
    "Install counts are rounded bands. 80000 means 80,000 or more, 0 means fewer than 10, and "
    "10000000 is the top band."
)
_ROW_NOTE = (
    "support_threads counts recent threads, about two months, and open_support_threads are the "
    "unresolved ones. business_model is what the maker declared. commercial means a free plugin "
    "with a paid version or paid support, canonical means an official WordPress.org plugin, and "
    "not_stated does not mean free. possibly_abandoned means no update for two years. A maker may "
    "be one person."
)
_TREND_NOTE = (
    "Downloads include updates by sites that already have the plugin, so a new release lifts them. "
    "The trend compares the last 28 full days with the 28 before."
)
_STALE_WORDS_NOTE = (
    "A word search mostly leaves out plugins that went years without an update. Use tag to see "
    "those."
)
_CEILING_NOTE = (
    "WordPress.org stops counting a word search at 10,000, so 10,000 or more matches exist and "
    "total is left empty."
)
_TAG_SIZE_NOTE = (
    "Sizes in similar_tags are WordPress.org's own counts and are larger than the list a tag gives."
)
_ONLY_HELPS_NOTE = "This account owns no plugin. It only contributes to plugins of others."
_PERSON = "WordPress.org account, usually a person"


class _Filters(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=150,
        description="Words for what the plugin does or its name, such as CRM or appointment form.",
    )
    tag: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description=(
            "Category tag that makers put on their plugin, such as crm, forms or payments. Gives "
            "a fuller list than query, and includes abandoned plugins."
        ),
    )
    min_installs: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Smallest number of active installs."
    )
    max_installs: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Largest install band to return."
    )
    business_model: BusinessModel | None = Field(
        default=None,
        description=(
            "commercial means the maker sells a paid version or support. community means a free "
            "community project. canonical means an official WordPress.org plugin. not_stated means "
            "nothing was declared."
        ),
    )
    min_rating: float | None = Field(
        default=None, ge=0, le=5, description="Lowest average rating in stars, for rated plugins."
    )
    min_open_threads: int | None = Field(
        default=None, ge=0, le=100_000, description="Smallest number of unresolved support threads."
    )
    updated_since: date | None = Field(
        default=None, description="Only plugins updated on or after this day."
    )
    not_updated_since: date | None = Field(
        default=None,
        description="Only plugins with no update on or after this day. Finds abandoned ones.",
    )
    added_since: date | None = Field(
        default=None, description="Only plugins first listed on or after this day."
    )
    offset: int = Field(default=0, ge=0, le=1_000, description="How many results to skip.")

    @model_validator(mode="after")
    def check_ranges(self) -> _Filters:
        low, high = self.min_installs, self.max_installs
        if low is not None and high is not None and low > high:
            raise ValueError("min_installs is larger than max_installs")
        first, last = self.updated_since, self.not_updated_since
        if first is not None and last is not None and first >= last:
            raise ValueError("updated_since must be before not_updated_since")
        for name in ("query", "tag"):
            if getattr(self, name) and not _key(getattr(self, name)):
                raise ValueError(f"{name} needs a letter or a number")
        return self


class PluginSearch(_Filters):
    author: str | None = Field(
        default=None,
        min_length=1,
        max_length=150,
        description="Maker name, WordPress.org username or profile link, such as WP Engine.",
    )
    sort: Literal[
        "best_match",
        "installs",
        "newest",
        "recently_updated",
        "longest_without_update",
        "rating",
        "open_threads",
    ] = Field(default="best_match", description="Order of the rows. best_match is WordPress order.")
    downloads_trend: bool = Field(
        default=False,
        description=(
            "Show whether downloads of each returned plugin grow or shrink. Makes one more request "
            "for each row, so limit must be 10 or less."
        ),
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many plugins to return.")

    @model_validator(mode="after")
    def check_trend(self) -> PluginSearch:
        if self.downloads_trend and self.limit > 10:
            raise ValueError("Set limit to 10 or less with downloads_trend")
        return self


class PluginGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    plugin: str = Field(
        min_length=1,
        max_length=200,
        description="Plugin slug, wordpress.org link or name, such as fluent-crm or Yoast SEO.",
    )
    daily_downloads: int = Field(
        default=0, ge=0, le=180, description="How many recent days of download counts to list."
    )
    include_text: bool = Field(
        default=False, description="Also return the installation guide, FAQ and changelog text."
    )


class MakerSearch(_Filters):
    min_total_installs: int | None = Field(
        default=None,
        ge=0,
        le=100_000_000,
        description="Smallest number of installs over all matching plugins of one maker.",
    )
    sort: Literal["installs", "plugins", "recently_updated", "open_threads"] = Field(
        default="installs", description="Order of the makers."
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many makers to return.")


class MakerGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    maker: str = Field(
        min_length=1,
        max_length=150,
        description="Maker name, WordPress.org username or profile link, such as WP Engine.",
    )
    limit: int = Field(
        default=20, ge=1, le=250, description="How many of the maker's plugins to list."
    )


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.findall(r"[^\W_]+", re.sub(r"['\u2019]", "", plain))


def _key(text: str) -> str:
    return "".join(_words(text))


_ENDINGS = frozenset(
    "inc llc llp ltd limited corp corporation co company gmbh kg ag bv nv ab aps oy sa sas srl "
    "pvt private pty plc team".split()
)


def _maker_words(text: str) -> list[str]:
    """The name without Team or a legal ending such as Inc or B.V., so Team Yoast is Yoast."""
    words = _words(re.sub(r"\b\w(?:\.\w)+\b", lambda found: found[0].replace(".", ""), text))
    if words[:1] == ["team"] and len(words) > 1:
        words = words[1:]
    while len(words) > 1 and words[-1] in _ENDINGS:
        words = words[:-1]
    return words


def _maker_key(text: str) -> str:
    return "".join(_maker_words(text))


def _number(value: JsonValue) -> int:
    try:
        return int(cast(str, value or 0))
    except (TypeError, ValueError):
        return 0


def _count(value: JsonValue) -> int | None:
    """A published number, or None where the publisher gives none. That is not zero."""
    known = isinstance(value, int | float | str) and not isinstance(value, bool)
    return _number(value) if known and re.fullmatch(r"\d+(?:\.\d+)?", str(value)) else None


def _sum(counts: Iterable[int | None]) -> int | None:
    """The sum, or None when one of the numbers is unknown."""
    held = [*counts]
    return None if None in held else sum(filter(None, held))


def _some(value: JsonValue) -> str | None:
    """Text without HTML marks. WordPress sends false, an empty text or # for nothing."""
    if not isinstance(value, str):
        return None
    text = " ".join(unescape(value).split())
    return None if text in {"", "#", "http://", "https://"} else text


def _link(value: JsonValue) -> str | None:
    """A web address. Only a written &amp; is undone, since unescape turns &currency into a sign."""
    if not isinstance(value, str):
        return None
    text = re.sub(r"&(?:amp|#0*38);", "&", value.strip())
    return None if text in {"", "#", "http://", "https://"} else text


def _day(value: JsonValue) -> str | None:
    found = re.match(r"\d{4}-\d\d-\d\d", str(value or ""))
    return found[0] if found else None


def _items(value: JsonValue) -> Facts:
    """WordPress sends an empty list where an object would have no entries."""
    return value if isinstance(value, dict) else {}


def _counts(value: JsonValue) -> Facts:
    """Numbers by day or by version. A brand new plugin has none."""
    counts = _items(value)
    if not isinstance(value, dict | list) or any(
        isinstance(count, bool | dict | list) or not str(count).replace(".", "").isdigit()
        for count in counts.values()
    ):
        raise UpstreamError("WordPress.org sent a count that is no number")
    return counts


def _soup(html: JsonValue) -> BeautifulSoup:
    text = html if isinstance(html, str) else ""
    # A bare & is text. The parser would read &currency_code in a link as a currency sign.
    return BeautifulSoup(re.sub(r"&(?!#?\w+;)", "&amp;", text), "html.parser")


def _plain(html: JsonValue) -> str | None:
    soup = _soup(html)
    for tag in soup.find_all(["p", "li", "h1", "h2", "h3", "h4", "h5", "br", "div", "tr"]):
        tag.insert_before("\n")
    lines = (" ".join(line.split()) for line in soup.get_text().splitlines())
    return "\n".join(line for line in lines if line) or None


def _site(row: Row) -> str | None:
    """The maker's own domain, or nothing for a page on a site that many people share.

    A site that many people share is still the own site of the company with its name.
    """
    link = row.get("homepage")
    try:
        host = (urlsplit(str(link or "")).hostname or "").removeprefix("www.")
    except ValueError:
        return None
    shared = r"(?:^|\.)(?:wordpress\.(?:org|com)|github\.(?:com|io)|gitlab\.com|google\.com"
    shared += r"|(?:facebook|twitter|x|linkedin|youtube|paypal|instagram)\.com)$"
    own = company_site(link)[0] or named_after(host, [_maker_name(row)])
    return host if own and "." in host and not re.search(shared, host) else None


def _username(row: Row) -> str:
    return str(row.get("author_profile") or "").rstrip("/").rpartition("/")[2].lower()


def _maker_name(row: Row) -> str | None:
    return _some(_soup(row.get("author")).get_text())


def _rating(row: Row) -> float | None:
    return round(_number(row.get("rating")) / 20, 1) if _number(row.get("num_ratings")) else None


def _model(row: Row) -> str:
    """Plugins hold one word here, or false. Themes hold a yes or no for each model."""
    if row.get("is_commercial"):
        return "commercial"
    if row.get("is_community"):
        return "community"
    return _some(row.get("business_model")) or "not_stated"


def _open_threads(row: Row) -> int | None:
    asked, solved = _count(row.get("support_threads")), _count(row.get("support_threads_resolved"))
    return None if asked is None or solved is None else max(0, asked - solved)


def _band(installs: int | None) -> str | None:
    if installs is None:
        return None
    return f"{installs:,}+" if installs >= 10 else "fewer than 10"


def _today() -> date:
    return datetime.now(UTC).date()


def _common(row: Row) -> Facts:
    """What plugins and themes both publish."""
    updated = _day(row.get("last_updated"))
    days = (_today() - date.fromisoformat(updated)).days if updated else None
    installs = _count(row.get("active_installs"))
    return {
        "name": _some(row.get("name")),
        "slug": row.get("slug"),
        "active_installs": installs,
        "installs_band": _band(installs),
        "rating": _rating(row),
        "ratings_count": _count(row.get("num_ratings")),
        "last_updated": updated,
        "days_since_update": days,
        "possibly_abandoned": days is not None and days >= _STALE_DAYS,
        "business_model": _model(row),
        "downloads_all_time": _count(row.get("downloaded")),
        "version": _some(row.get("version")),
        "requires_wordpress": _some(row.get("requires")),
        "requires_php": _some(row.get("requires_php")),
        "tags": [str(unescape(str(tag))) for tag in _items(row.get("tags")).values()],
    }


def _plugin(row: Row) -> Facts:
    ratings = _items(row.get("ratings"))
    return {
        **_common(row),
        "url": f"https://wordpress.org/plugins/{row.get('slug')}/",
        "maker": _maker_name(row),
        "maker_username": _username(row) or None,
        "maker_profile_url": _link(row.get("author_profile")),
        "website": _link(row.get("homepage")),
        "website_domain": _site(row),
        "summary": _some(row.get("short_description")),
        "ratings_by_stars": {stars: _count(ratings.get(stars)) for stars in "54321"},
        "support_threads": _count(row.get("support_threads")),
        "support_threads_resolved": _count(row.get("support_threads_resolved")),
        "open_support_threads": _open_threads(row),
        "added": _day(row.get("added")),
        "tested_up_to_wordpress": _some(row.get("tested")),
        "needs_plugins": row.get("requires_plugins") or [],
        "paid_support_url": _link(row.get("commercial_support_url")),
        "code_url": _link(row.get("repository_url")),
        "donate_url": _link(row.get("donate_link")),
        "download_url": _link(row.get("download_link")),
    }


def _theme(row: Row) -> Facts:
    author = _items(row.get("author"))
    return {
        **_common(row),
        "url": f"https://wordpress.org/themes/{row.get('slug')}/",
        "maker_website": _link(author.get("author_url")),
        "summary": _some(row.get("description")),
        "added": _day(row.get("creation_time")),
        "preview_url": _link(row.get("preview_url")),
        "paid_support_url": _link(row.get("external_support_url")),
        "code_url": _link(row.get("external_repository_url")),
    }


def _passes(row: Row, options: _Filters) -> bool:
    installs, threads = _count(row.get("active_installs")), _open_threads(row)
    updated, added = _day(row.get("last_updated")) or "", _day(row.get("added")) or ""
    return (
        (options.min_installs is None or (installs or 0) >= options.min_installs)
        and (options.max_installs is None or (installs or 0) <= options.max_installs)
        and (installs is not None or options.min_installs is options.max_installs is None)
        and (options.business_model is None or _model(row) == options.business_model)
        and (options.min_rating is None or (_rating(row) or -1) >= options.min_rating)
        and (options.min_open_threads is None or (threads or 0) >= options.min_open_threads)
        and (options.updated_since is None or updated >= options.updated_since.isoformat())
        and (
            options.not_updated_since is None
            or "" < updated < options.not_updated_since.isoformat()
        )
        and (options.added_since is None or added >= options.added_since.isoformat())
    )


_FILTERS = (
    "min_installs max_installs business_model min_rating min_open_threads updated_since "
    "not_updated_since added_since"
).split()


def _used_filters(options: _Filters) -> list[str]:
    return [name for name in _FILTERS if getattr(options, name) is not None]


def _mentions(row: Row, words: Sequence[str]) -> bool:
    """Whether each word starts a word of the listing, so form finds forms and ai skips email."""
    tags = " ".join(str(tag) for tag in _items(row.get("tags")).values())
    parts = _words(unescape(f"{row.get('name')} {row.get('short_description')} {tags}"))
    joined = {a + b for a, b in pairwise(parts)}

    def has(word: str) -> bool:
        if not word.isascii():  # Some scripts put no space between words.
            return word in " ".join(parts)
        return any(part == word if len(word) < 3 else part.startswith(word) for part in parts)

    # e-commerce and ecommerce are the same.
    return all(map(has, words)) or "".join(words) in joined.union(parts)


def _has_tag(row: Row, tag: str) -> bool:
    return any(_key(tag) in (_key(k), _key(str(v))) for k, v in _items(row.get("tags")).items())


_GENERIC = frozenset({"wordpress", "plugin", "plugins", "for"})


def _search_words(text: str) -> str:
    """CRM plugins for WordPress is a search for CRM. Plugin Check is a name and stays whole."""
    tail = r"(?:\s+(?:wordpress\s+)?plugins?)?(?:\s+for\s+wordpress)?$"
    kept = re.sub(tail, "", text, flags=re.IGNORECASE)
    return kept if set(_words(kept)) - _GENERIC else text


def _tag_slug(tag: str) -> str:
    """Accents go from Latin letters only. In Cyrillic or Japanese they make another letter."""
    text = unicodedata.normalize("NFKD", re.sub(r"['\u2019]", "", tag.casefold()))
    text = unicodedata.normalize("NFC", re.sub(r"([a-z])[\u0300-\u036f]+", r"\1", text))
    # Letters, marks and numbers stay. Hindi vowels are marks.
    kept = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text)
    return "-".join(kept.split())


def _near_tags(typed: str, tags: Iterable[str]) -> list[str]:
    """Tags with a part that starts like the typed one. A short tag must be a whole part."""
    end = "(?:-|$)" if len(typed) < 3 else ""
    near = [tag for tag in tags if re.search(rf"(?:^|-){re.escape(typed)}{end}", tag)]
    return near or (get_close_matches(typed, tags, n=8) if len(typed) > 2 else [])


_ORDERS: dict[str, Callable[[Row], tuple[object, ...]]] = {
    "installs": lambda r: (-_number(r.get("active_installs")),),
    "newest": lambda r: (-_ordinal(r.get("added")),),
    "recently_updated": lambda r: (-_ordinal(r.get("last_updated")),),
    "longest_without_update": lambda r: (_ordinal(r.get("last_updated")) or 9**9,),
    "rating": lambda r: (-(_rating(r) or 0), -_number(r.get("num_ratings"))),
    "open_threads": lambda r: (-(_open_threads(r) or 0),),
}
_MAKER_ORDERS = {
    "installs": "total_installs",
    "plugins": "plugins_count",
    "recently_updated": "last_updated",
    "open_threads": "open_support_threads",
}


def _ordinal(value: JsonValue) -> int:
    day = _day(value)
    return date.fromisoformat(day).toordinal() if day else 0


def _trend(counts: dict[str, JsonValue]) -> Facts:
    """Compare two spans of whole weeks. The day still running is left out."""
    today = _today().isoformat()
    days = {day: _number(count) for day, count in counts.items() if _day(day) and day < today}
    if not days:
        return {"trend": "no_full_day_yet"}
    end, start = date.fromisoformat(max(days)), min(days)

    def total(skip: int) -> int | None:
        first = end - timedelta(days=skip + _TREND_DAYS - 1)
        last = end - timedelta(days=skip)
        if first.isoformat() < start:
            return None
        return sum(n for day, n in days.items() if first.isoformat() <= day <= last.isoformat())

    recent, before = total(0), total(_TREND_DAYS)
    change = round(100 * (recent - before) / before, 1) if recent is not None and before else None
    label = "too_new_to_compare" if before is None else "no_downloads_before"
    if change is not None:
        label = "growing" if change >= 10 else "shrinking" if change <= -10 else "steady"
    return {
        "trend": label,
        "last_28_days": recent,
        "previous_28_days": before,
        "change_percent": change,
        "last_day": end.isoformat(),
    }


def _reviews(html: JsonValue) -> list[JsonValue]:
    found: list[JsonValue] = []
    for review in _soup(html).select("div.review"):

        def text(css: str, review: object = review) -> str | None:
            part = cast(BeautifulSoup, review).select_one(css)
            return _plain(str(part)) if part else None

        stars = review.select_one("[data-rating]")
        found.append(
            {
                "title": text(".review-title"),
                "stars": _number(str(stars["data-rating"])) if stars else None,
                "date": text(".review-date"),
                "text": text(".review-body"),
                "reviewer": text(".reviewer-name"),
                "reviewer_label": _PERSON,
            }
        )
    return found


def _links(html: JsonValue) -> list[JsonValue]:
    """Links in the description, such as the pricing page, documentation and social pages."""
    found: dict[str, JsonValue] = {}
    for link in _soup(html).select("a[href^=http]"):
        found.setdefault(str(link["href"]), _some(link.get_text()))
    return [{"text": text, "url": url} for url, text in found.items()]


@dataclass
class _Listing:
    """Rows read so far, and how many the publisher says there are."""

    rows: list[Row] = field(default_factory=list)
    total: int = 0
    urls: list[str] = field(default_factory=list)
    done: bool = True
    repeat_installs: int = 0
    capped: bool = False

    @property
    def complete(self) -> bool:
        return self.done and len(self.rows) >= self.total

    @property
    def cut_note(self) -> str:
        """Why rows are missing. Plugins with equal installs can change places between pages."""
        if self.complete:
            return ""
        if self.done:
            missing = self.total - len(self.rows)
            return (
                f"WordPress.org repeated {missing:,} plugins on its pages, so as many others of "
                f"its {self.total:,} matches may be missing here. The largest repeated "
                f"one has {_band(self.repeat_installs)} installs, so the missing ones are likely "
                "no larger."
            )
        total = f"{self.total:,}{' or more' if self.capped else ''}"
        return (
            f"Only the first {len(self.rows):,} of {total} matches were read, to keep "
            "requests few. Narrow the words or the tag to reach the rest."
        )


@dataclass
class _Maker:
    username: str
    name: str | None
    listing: _Listing
    others: list[JsonValue]

    @property
    def owned(self) -> list[Row]:
        return [row for row in self.listing.rows if _username(row) == self.username]


def _makers(rows: Iterable[Row]) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = {}
    for row in rows:
        if _username(row):
            grouped.setdefault(_username(row), []).append(row)
    return grouped


def _installs(rows: Iterable[Row]) -> int | None:
    return _sum(_count(row.get("active_installs")) for row in rows)


def _common_name(rows: Sequence[Row]) -> str | None:
    """The name on the maker's most used plugins. One account can use several."""
    names: Counter[str] = Counter()
    for row in rows:
        names[_maker_name(row) or ""] += _number(row.get("active_installs")) + 1
    return (names.most_common(1)[0][0] or None) if names else None


def _maker(username: str, rows: Sequence[Row]) -> Facts:
    sites = Counter(site for row in rows if (site := _site(row)))
    total = _installs(rows)
    rated = [row for row in rows if _number(row.get("num_ratings"))]
    votes = sum(_number(row.get("num_ratings")) for row in rated)
    points = sum(_number(row.get("rating")) * _number(row.get("num_ratings")) for row in rated)
    tags = Counter(str(unescape(str(t))) for row in rows for t in _items(row.get("tags")).values())
    stale = [row for row in rows if _common(row)["possibly_abandoned"]]
    days = [day for row in rows if (day := _day(row.get("last_updated")))]
    return {
        "maker": _common_name(rows),
        "username": username,
        "profile_url": f"{_PROFILE}{username}/",
        "names_used": sorted({name for row in rows if (name := _maker_name(row))}),
        "website_domains": [site for site, _ in sites.most_common()],
        "plugins_count": len(rows),
        "total_installs": total,
        "total_installs_band": _band(total),
        "average_rating": round(points / votes / 20, 1) if votes else None,
        "ratings_count": votes,
        "support_threads": _sum(_count(row.get("support_threads")) for row in rows),
        "open_support_threads": _sum(_open_threads(row) for row in rows),
        "commercial_plugins": sum(_model(row) == "commercial" for row in rows),
        "possibly_abandoned_plugins": len(stale),
        "last_updated": max(days, default=None),
        "top_tags": [tag for tag, _ in tags.most_common(8)],
    }


class WordPressPluginsAdapter(SourceAdapter):
    provider_id = "wordpress-plugins"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(_KEPT_SECONDS)
        self._reads = 0
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"plugins.search", "plugins.get", "makers.search", "makers.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="WordPress plugin directory",
            description=(
                "Every free plugin listed on WordPress.org with its maker, website, installs, "
                "rating, support threads, last update and business model, plus each maker's "
                "plugins and themes."
            ),
            homepage="https://wordpress.org/plugins/",
            license=_LICENSE,
            attribution="WordPress.org plugin and theme directories, and the plugin makers",
            capabilities=(
                CapabilityDescriptor(
                    id="plugins.search",
                    summary=(
                        "Which WordPress plugins do CRM, forms, payments or another job, how "
                        "many sites use them, who makes them, are they paid, and which are "
                        "growing or abandoned?"
                    ),
                    input_model=PluginSearch,
                ),
                CapabilityDescriptor(
                    id="plugins.get",
                    summary=(
                        "How popular is this WordPress plugin, who makes it, are downloads "
                        "growing, what do reviews say and how many support threads are open?"
                    ),
                    input_model=PluginGet,
                ),
                CapabilityDescriptor(
                    id="makers.search",
                    summary=(
                        "Which software makers have a WordPress plugin for CRM, forms, payments "
                        "or another job, ranked by total installs, with their websites?"
                    ),
                    input_model=MakerSearch,
                ),
                CapabilityDescriptor(
                    id="makers.get",
                    summary=(
                        "Which WordPress plugins and themes does this software company make, and "
                        "how many installs do they have in total?"
                    ),
                    input_model=MakerGet,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if self._reads > _KEPT_PAGES:
            self._memory, self._reads = Memory(_KEPT_SECONDS), 0
        if isinstance(options, PluginSearch):
            return await self._search(options)
        if isinstance(options, MakerSearch):
            return await self._maker_search(options)
        if isinstance(options, PluginGet):
            return await self._get(options)
        return await self._maker_get(cast(MakerGet, options))

    async def _fetch(
        self,
        url: str,
        params: dict[str, str | int],
        check: Callable[[JsonValue], object],
        *,
        gone: bool = False,
    ) -> HttpResult:
        """One read, kept for half an hour so that a second page does not ask again.

        An answer that fails ``check`` is not kept. With ``gone``, HTTP 404 is an answer.
        """

        async def read() -> HttpResult:
            self._reads += 1
            result = await self._http.get(
                url, params=params, allowed_hosts=(HOST,), timeout_seconds=_TIMEOUT_SECONDS
            )
            if gone and result.status_code == 404:
                body = as_object(result.json(), context="WordPress.org answer")
                identified(body, "error", context="the WordPress.org answer")
            else:
                ensure_success(result, provider="WordPress.org")
                check(result.json())
            return result

        return await self._memory.remember(f"{url} {params}", read)

    async def _object(
        self,
        url: str,
        params: dict[str, str | int],
        check: Callable[[Facts], object] = lambda _: None,
    ) -> tuple[Facts, str]:
        def read(value: JsonValue) -> Facts:
            body = as_object(value, context="WordPress.org answer")
            check(body)
            return body

        result = await self._fetch(url, params, read)
        return read(result.json()), result.source_url()

    async def _list(
        self,
        match: dict[str, str],
        keep: Callable[[Row], bool] = lambda _: True,
        need: int | None = None,
        *,
        kind: str = "plugins",
        since: date | None = None,
    ) -> _Listing:
        """Read pages until ``need`` rows pass ``keep``, all rows are read, or the cap is hit."""
        words = "search" in match
        size, most = (_WORD_PAGE, _WORD_PAGES) if words else (_LIST_PAGE, _LIST_PAGES)
        params: dict[str, str | int] = {"action": f"query_{kind}"}
        params |= {f"request[{name}]": value for name, value in match.items()}
        params["request[per_page]"] = size
        extra = "business_model repository_url commercial_support_url downloaded active_installs"
        extra += " last_updated creation_time extended_author tags"
        params |= {f"request[fields][{name}]": 1 for name in extra.split()}
        unused = "icons sections versions screenshot_url" + (
            " description" if kind == "plugins" else ""
        )
        params |= {f"request[fields][{name}]": 0 for name in unused.split()}
        listing, seen, kept = _Listing(), set[str](), 0

        def parts(body: Facts) -> tuple[Facts, list[JsonValue]]:
            info = as_object(body.get("info"), context="WordPress.org list")
            return info, as_list(body.get(kind), context="WordPress.org list")

        for page in range(1, most + 1):
            body, url = await self._object(
                _PLUGINS if kind == "plugins" else _THEMES, {**params, "request[page]": page}, parts
            )
            info, rows = parts(body)
            listing.total = _number(info.get("results"))
            listing.capped = words and listing.total >= _WORD_CEILING
            listing.urls.append(url)
            for item in rows:
                context = "a row of the WordPress.org list"
                row = identified(as_object(item, context=context), "slug", context=context)
                if str(row.get("slug")) not in seen:
                    seen.add(str(row.get("slug")))
                    listing.rows.append(row)
                    kept += keep(row)
                else:
                    installs = _number(row.get("active_installs"))
                    listing.repeat_installs = max(listing.repeat_installs, installs)
            listing.done = page * size >= listing.total or not rows
            if since and rows and _ordinal(listing.rows[-1].get("added")) < since.toordinal():
                # The newest come first, so every later page is too old.
                listing.done, listing.total = True, len(listing.rows)
            if listing.done or (need is not None and kept >= need):
                break
        return listing

    async def _tags(self) -> dict[str, int]:
        """The thousand most used tags and how many plugins carry each."""

        def check(body: Facts) -> None:
            for facts in body.values():
                as_object(facts, context="WordPress.org tag")

        asked: dict[str, str | int] = {"action": "hot_tags", "request[number]": 1000}
        body, _ = await self._object(_PLUGINS, asked, check)
        return {tag: _number(_items(facts).get("count")) for tag, facts in body.items()}

    async def _candidates(
        self, options: _Filters, keep: Callable[[Row], bool], need: int | None
    ) -> tuple[_Listing, Facts, list[str]]:
        """The list that fits the question, how it was asked, and what to tell the reader."""
        match: dict[str, str] = {}
        notes: list[str] = []
        if options.query:
            match["search"] = _search_words(options.query)
            if (
                options.not_updated_since
                or getattr(options, "sort", "") == "longest_without_update"
            ):
                notes.append(_STALE_WORDS_NOTE)
        if options.tag:
            match["tag"] = _tag_slug(options.tag)
        if not match:
            newest = options.added_since or getattr(options, "sort", "") == "newest"
            match["browse"] = "new" if newest else "popular"
        since = options.added_since if match.get("browse") == "new" else None
        listing = await self._list(match, keep, need, since=since)
        asked: Facts = dict(match)
        if options.tag:
            typed = match["tag"]
            try:
                tags = await self._tags()
            except UpstreamError:
                note_unread()
                tags = {}
                notes.append("The list of similar tags could not be read.")

            def stem(tag: str) -> str:
                return _key(tag).removesuffix("s")

            same = [tag for tag in tags if tag != typed and stem(tag) == stem(typed)]
            if not listing.rows and not options.query and same:
                asked["tag"] = match["tag"] = max(same, key=lambda tag: tags[tag])
                listing = await self._list(match, keep, need)
                notes.append(f"No plugin has the tag {typed}, so {match['tag']} was used.")
            asked["similar_tags"] = [
                {"tag": tag, "plugins": tags[tag]}
                for tag in dict.fromkeys([*same, *_near_tags(typed, tags)])
                if tag != match["tag"]
            ][:8]
            if asked["similar_tags"]:
                notes.append(_TAG_SIZE_NOTE)
        if not listing.rows:
            notes.append("WordPress.org has no plugin for these words or this tag. Try other ones.")
        return listing, asked, notes

    async def _search(self, options: PluginSearch) -> AdapterResult:
        words = _words(options.query or "")
        words = [word for word in words if word not in _GENERIC] or words

        def keep(row: Row) -> bool:
            return _passes(row, options)

        end = options.offset + options.limit
        maker: _Maker | None = None
        whole = True
        if options.author:
            maker = await self._resolve(options.author)
            listing = maker.listing
            notes: list[str] = [] if maker.owned else [_ONLY_HELPS_NOTE]
            asked: Facts = {"author": maker.username, "other_makers_with_this_name": maker.others}
            found = [
                row
                for row in maker.owned
                if keep(row)
                and _mentions(row, words)
                and (options.tag is None or _has_tag(row, options.tag))
            ]
            whole_name = _key(options.query or "")
            found.sort(key=lambda row: whole_name not in _key(_some(row.get("name")) or ""))
            read = len(maker.owned)
        else:
            listed = not (options.query or options.tag)
            sorted_already = {"best_match"} | ({"newest"} if listed else set())
            whole = options.sort not in sorted_already
            listing, asked, notes = await self._candidates(
                options, keep, None if whole else end + 1
            )
            found = [row for row in listing.rows if keep(row)]
            read = len(listing.rows)
        if options.sort in _ORDERS:
            found.sort(key=_ORDERS[options.sort])
        filtered = bool(_used_filters(options)) or bool(maker)
        unknown = filtered or listing.capped
        total = len(found) if listing.complete else None if unknown else listing.total
        shown = found[options.offset : end]
        rows = [_plugin(row) for row in shown]
        urls = list(listing.urls)
        if not listing.complete and (filtered or whole or len(found) <= end):
            notes.append(listing.cut_note)
        elif listing.capped:
            notes.append(_CEILING_NOTE)
        notes.extend(self._gap_notes(options, read, len(found), "results"))
        if options.downloads_trend and rows:
            for row, (counts, url) in zip(
                rows,
                await asyncio.gather(*(self._downloads(str(row["slug"])) for row in rows)),
                strict=True,
            ):
                row["downloads"] = {"trend": "not_available"} if counts is None else _trend(counts)
                urls.append(url)
            notes.append(_TREND_NOTE)
        more = end < len(found)
        data: Facts = {
            "asked": asked,
            "count": len(rows),
            "total": total,
            "plugins": rows,
            "note": " ".join([*notes, _INSTALLS_NOTE, _ROW_NOTE]),
        }
        return AdapterResult(
            data=data,
            source_urls=urls,
            page=Page(total=total, next_cursor=str(end) if more else None),
            primitives=[self._product(row) for row in rows],
        )

    @staticmethod
    def _gap_notes(options: _Filters, read: int, found: int, what: str) -> list[str]:
        """Why nothing is shown."""
        if read and not found:
            used = ", ".join(_used_filters(options)) or "the words or tag"
            return [f"{read:,} plugins were read and none passed {used}."]
        if found and options.offset >= found:
            return [f"offset skips all {found:,} {what}."]
        return []

    async def _downloads(self, slug: str) -> tuple[dict[str, JsonValue] | None, str]:
        """Downloads by day for about six months, or nothing when the counter fails."""
        url = f"{_STATS}downloads.php"
        try:
            result = await self._fetch(url, {"slug": slug, "limit": 180}, _counts)
            return _counts(result.json()), result.source_url()
        except UpstreamError:
            note_unread()
            return None, f"{url}?slug={slug}&limit=180"

    async def _versions(self, slug: str) -> tuple[dict[str, JsonValue] | None, str]:
        url = f"{_STATS}{slug}"
        try:
            result = await self._fetch(url, {}, _counts)
            return _counts(result.json()), result.source_url()
        except UpstreamError:
            note_unread()
            return None, url

    async def _info(self, slug: str) -> tuple[Row, str] | None:
        """The full listing, or the closing notice of a removed plugin."""
        params: dict[str, str | int] = {
            "action": "plugin_information",
            "request[slug]": slug,
            "request[fields][icons]": 1,
            "request[fields][downloaded]": 1,
            "request[fields][language_packs]": 1,
            "request[fields][short_description]": 1,
        }

        def check(value: JsonValue) -> None:
            body = as_object(value, context="WordPress.org plugin")
            if body.get("closed"):
                return
            identified(body, "slug", context="the WordPress.org plugin record")
            if _count(body.get("active_installs")) is None:
                raise UpstreamError("The WordPress.org plugin record has no active_installs")

        result = await self._fetch(_PLUGINS, params, check, gone=True)
        body = as_object(result.json(), context="WordPress.org plugin")
        if result.status_code == 404 and not body.get("closed"):
            return None
        return body, result.source_url()

    async def _find(self, typed: str) -> tuple[Row, str, str, str]:
        """A link or slug is read directly. A name must equal the plugin's name or its start.

        A word such as HubSpot can be the slug of a plugin that closed years ago, while the maker's
        real plugin has another slug. So the name is searched too before a closed one is returned.
        """
        link = re.search(
            r"wordpress\.org/(?:support/)?(?:[a-z-]+/)?plugins?/([a-z0-9-]+)", typed.lower()
        )
        slug = link[1] if link else typed.lower()
        direct = bool(re.fullmatch(r"[a-z0-9-]+", slug))
        found = await self._info(slug) if direct else None
        if found and (link or not found[0].get("closed")):
            return *found, "slug", ""
        if link:
            raise ResourceNotFound(f"WordPress.org has no plugin with the slug {slug}")
        listing = await self._list({"search": typed}, need=1)

        def names(row: Row) -> set[str]:
            name = _some(row.get("name")) or ""
            start = re.split(r"\s+[-\u2013\u2014|]\s+|[:|(\u2013\u2014]", name)[0]
            return {_key(name), _key(start), _key(str(row.get("slug")))}

        wanted = {_key(typed), _key(_search_words(typed))}
        same = [row for row in listing.rows if wanted & names(row)]
        if same:
            best = max(same, key=lambda row: _number(row.get("active_installs")))
            if named := await self._info(str(best["slug"])):
                older = f"Another plugin, with the slug {slug}, is closed." if found else ""
                return *named, "name", older
        guess = _tag_slug(typed)
        if not direct and re.fullmatch(r"[a-z0-9-]+", guess):
            found = await self._info(guess)
        titled = [
            row
            for row in listing.rows
            if _key(typed) in _key(f"{_some(row.get('name'))} {row.get('slug')}")
        ]
        rows = titled if found else titled or listing.rows
        near = ", ".join(f"{row['slug']} ({_some(row.get('name'))})" for row in rows[:5])
        if found:
            if not found[0].get("closed"):
                return *found, "slug", ""
            others = f"Open plugins with this in the name are {near}. Ask for one by its slug."
            return *found, "slug", others if near else "No open plugin has this in its name."
        raise ResourceNotFound(
            f"No plugin on WordPress.org has the name or slug {typed}. "
            + (f"The closest are {near}." if near else "The search found nothing close.")
        )

    async def _get(self, options: PluginGet) -> AdapterResult:
        if not _key(options.plugin):
            raise InvalidOptions("plugin needs a letter or a number")
        row, url, matched, others = await self._find(options.plugin)
        slug = str(row.get("slug"))
        if row.get("closed"):
            facts: Facts = {
                "status": "closed",
                "matched_on": matched,
                "name": _some(row.get("name")),
                "slug": slug,
                "url": f"https://wordpress.org/plugins/{slug}/",
                "closed_date": _day(row.get("closed_date")),
                "closed_reason": _some(row.get("reason_text")),
                "closed_notice": _some(row.get("description")),
                "note": (
                    "WordPress.org closed this plugin and no longer publishes its installs, rating "
                    f"or maker. Sites that already have it may still run it. {others}"
                ).strip(),
            }
            return AdapterResult(data=facts, source_urls=[url], primitives=[self._product(facts)])
        (counts, days_url), (versions, versions_url) = await asyncio.gather(
            self._downloads(slug), self._versions(slug)
        )
        sections = _items(row.get("sections"))
        art = {**_items(row.get("banners")), **_items(row.get("icons"))}
        facts = {
            "status": "open",
            "matched_on": matched,
            **_plugin(row),
            "support_url": _link(row.get("support_url")),
            "preview_url": _link(row.get("preview_link")),
            "guideline_labels": row.get("guideline_labels") or [],
            "contributors": [
                {
                    "username": username,
                    "name": _some(_items(who).get("display_name")),
                    "profile_url": _link(_items(who).get("profile")),
                    "label": _PERSON,
                }
                for username, who in _items(row.get("contributors")).items()
            ],
            "description": _plain(sections.get("description")),
            "description_links": _links(sections.get("description")),
            "recent_reviews": _reviews(sections.get("reviews")),
            "screenshots": [
                {"url": _items(s).get("src"), "caption": _some(_items(s).get("caption"))}
                for s in _items(row.get("screenshots")).values()
            ],
            "logo_url": art.get("svg") or art.get("2x") or art.get("1x") or None,
            "banner_url": art.get("high") or art.get("low") or None,
            "languages": sorted(
                str(_items(pack).get("language"))
                for pack in cast("list[JsonValue]", row.get("language_packs") or [])
            ),
            "past_versions_count": len(set(_items(row.get("versions"))) - {"trunk"}),
            "percent_of_sites_by_version": {
                name: round(float(cast(float, share)), 2) for name, share in versions.items()
            }
            if versions
            else None,
            "downloads": {"trend": "not_available"} if counts is None else _trend(counts),
        }
        if options.daily_downloads:
            facts["daily_downloads"] = {
                day: _number(count)
                for day, count in sorted((counts or {}).items())[-options.daily_downloads :]
            }
        if options.include_text:
            for name in ("installation", "faq", "changelog"):
                facts[name] = _plain(sections.get(name))
        gaps = [others] if others else []
        if counts is None:
            gaps.append("The daily download counts could not be read.")
        if versions is None:
            gaps.append("The share of sites by version could not be read.")
        elif not versions:
            gaps.append("WordPress.org has no version shares for this plugin yet.")
        people = "Contributors and reviewers are people. Text and links are the maker's own words."
        facts["note"] = " ".join([*gaps, _INSTALLS_NOTE, _ROW_NOTE, _TREND_NOTE, people])
        return AdapterResult(
            data=facts,
            source_urls=[url, days_url, versions_url],
            primitives=[self._product(facts)],
        )

    async def _maker_search(self, options: MakerSearch) -> AdapterResult:
        def keep(row: Row) -> bool:
            return _passes(row, options)

        listing, asked, notes = await self._candidates(options, keep, None)
        kept = [row for row in listing.rows if keep(row)]
        makers = []
        for username, rows in _makers(kept).items():
            facts = _maker(username, rows)
            if _number(facts["total_installs"]) >= (options.min_total_installs or 0):
                rows = sorted(rows, key=_ORDERS["installs"])
                facts["plugins"] = [
                    {
                        name: value
                        for name, value in _plugin(row).items()
                        if name in {"name", "slug", "url", "website", "business_model"}
                        or name in {"active_installs", "rating", "last_updated", "added"}
                    }
                    for row in rows[:5]
                ]
                makers.append(facts)
        column = _MAKER_ORDERS[options.sort]
        none = "" if column == "last_updated" else 0
        makers.sort(key=lambda m: (m[column] or none, m["total_installs"] or 0), reverse=True)
        end = options.offset + options.limit
        shown = makers[options.offset : end]
        if not listing.complete:
            notes.append(listing.cut_note)
        if kept and not makers:
            notes.append(f"{len(kept):,} plugins fit and no maker reaches min_total_installs.")
        else:
            notes.extend(self._gap_notes(options, len(listing.rows), len(makers), "makers"))
        total = len(makers) if listing.complete else None
        notes.append(
            "Counts and totals cover only the matching plugins. plugins lists the five with most "
            "installs. Use makers.get for everything one maker has. A site that runs two plugins "
            "is counted twice in total_installs."
        )
        return AdapterResult(
            data={
                "asked": asked,
                "count": len(shown),
                "total": total,
                "plugins_read": len(listing.rows),
                "makers": shown,
                "note": " ".join([*notes, _INSTALLS_NOTE, _ROW_NOTE]),
            },
            source_urls=listing.urls,
            page=Page(total=total, next_cursor=str(end) if end < len(makers) else None),
            primitives=[self._organization(facts) for facts in shown],
        )

    async def _resolve(self, typed: str) -> _Maker:
        """Find the account behind a link, a username or a maker name.

        The username is often not the name, so the name is also searched and the account with the
        most installs wins. The others are returned too.
        """
        link = re.search(r"profiles\.wordpress\.org/([^/?#\s]+)", typed.lower())
        if link:
            listing = await self._list({"author": link[1]})
            if not listing.rows:
                raise ResourceNotFound(f"The WordPress.org account {link[1]} has no plugins")
            mine = _makers(listing.rows).get(link[1], [])
            return _Maker(link[1], _common_name(mine), listing, [])
        words = _maker_words(typed)
        if not words:
            raise InvalidOptions("The maker name needs a letter or a number")
        guesses = dict.fromkeys([_key(typed), "".join(words), "-".join(words)])
        if re.fullmatch(r"[\w.@-]+", typed):
            guesses = dict.fromkeys([typed.lower(), *guesses])
        read = await asyncio.gather(
            *(self._list({"author": guess}) for guess in guesses),
            self._list({"search": typed if words == _words(typed) else " ".join(words)}, need=1),
        )
        listings = dict(zip(guesses, read[:-1], strict=True))
        makers = _makers(row for listing in read for row in listing.rows)
        wanted = _maker_key(typed)
        fits: dict[str, int] = {}
        for username, rows in makers.items():
            unique = {str(row["slug"]): row for row in rows}.values()
            if _key(username) in {_key(typed), wanted} or any(
                _maker_key(_maker_name(row) or "") == wanted for row in unique
            ):
                fits[username] = _installs(unique) or 0
        for guess, listing in listings.items():
            if listing.rows:  # This account only contributes to plugins of others.
                fits.setdefault(guess, -1)
        if not fits:
            near = [
                f"{_common_name(rows)} ({username})"
                for username, rows in makers.items()
                if wanted in _key(_common_name(rows) or "")
            ]
            raise ResourceNotFound(
                f"No WordPress.org plugin maker is named {typed}. "
                + (f"Close ones are {', '.join(near[:5])}. " if near else "")
                + "Try the username from the maker's profile link, or makers.search."
            )
        best = max(fits, key=lambda username: fits[username])
        listing = listings.get(best) or await self._list({"author": best})
        mine = _makers(listing.rows).get(best, [])
        others: list[JsonValue] = [
            {"username": username, "name": _common_name(makers.get(username, []))}
            for username in fits
            if username != best
        ]
        return _Maker(best, _common_name(mine), listing, others)

    async def _maker_get(self, options: MakerGet) -> AdapterResult:
        maker = await self._resolve(options.maker)
        notes = [] if maker.listing.complete else [maker.listing.cut_note]
        urls = list(maker.listing.urls)
        themes: list[Facts] = []
        unread = False
        try:
            found = await self._list({"author": maker.username}, kind="themes")
            themes = [_theme(row) for row in found.rows]
            urls.extend(found.urls)
            if not found.done:
                notes.append(f"Only {len(themes):,} of {found.total:,} themes were read.")
        except UpstreamError:
            note_unread()
            unread = True
            notes.append("The maker's themes could not be read.")
        owned = sorted(maker.owned, key=_ORDERS["installs"])
        helped = [row for row in maker.listing.rows if _username(row) != maker.username]
        helped.sort(key=_ORDERS["installs"])
        if not owned:
            notes.append(_ONLY_HELPS_NOTE)
        themes.sort(key=lambda theme: -_number(theme["active_installs"]))
        most = max(options.limit, _HELPED)
        for name, shown, rows in (
            ("plugins", options.limit, owned),
            ("themes", options.limit, themes),
            ("contributes_to", most, helped),
        ):
            if len(rows) > shown:
                more = " Raise limit for more." if options.limit < 250 else ""
                notes.append(f"{name} lists {shown} of {len(rows)}, most installs first.{more}")
        if maker.others:
            notes.append("Other accounts use this name too. See other_makers_with_this_name.")
        facts: Facts = {
            **_maker(maker.username, owned),
            "theme_websites": sorted(
                {str(t["maker_website"]) for t in themes if t["maker_website"]}
            ),
            "plugins": [_plugin(row) for row in owned[: options.limit]],
            "themes_count": None if unread else len(themes),
            "theme_installs": None
            if unread
            else _sum(_count(theme["active_installs"]) for theme in themes),
            "themes": themes[: options.limit],
            "contributes_to_count": len(helped),
            "contributes_to": [
                {"name": _some(row.get("name")), "slug": row["slug"], "maker": _maker_name(row)}
                for row in helped[:most]
            ],
            "other_makers_with_this_name": maker.others,
        }
        notes.append(
            "total_installs adds up the maker's own plugins, so a site that runs two is counted "
            "twice. contributes_to lists plugins that belong to other makers."
        )
        facts["note"] = " ".join([*notes, _INSTALLS_NOTE, _ROW_NOTE])
        return AdapterResult(data=facts, source_urls=urls, primitives=[self._organization(facts)])

    def _product(self, facts: Facts) -> Primitive:
        updated = _day(facts.get("last_updated"))
        heavy = {"description", "description_links", "recent_reviews", "contributors", "note"}
        heavy |= {"installation", "faq", "changelog", "daily_downloads", "screenshots"}
        heavy |= {"name", "summary", "tags", "url", "download_url", "rating", "languages"}
        name = str(facts["name"] or facts["slug"])
        return Product(
            id=f"{self.provider_id}:plugin:{facts['slug']}",
            provider=self.provider_id,
            title=name,
            name=name,
            brand=cast("str | None", facts.get("maker")),
            summary=cast("str | None", facts.get("summary") or facts.get("closed_notice")),
            url=cast("str | None", facts["url"]),
            rating=cast("float | None", facts.get("rating")),
            identifiers={"wordpress_plugin": str(facts["slug"])},
            labels=[str(tag) for tag in cast("list[JsonValue]", facts.get("tags") or [])],
            updated_at=datetime.fromisoformat(updated).replace(tzinfo=UTC) if updated else None,
            attributes={k: v for k, v in facts.items() if k not in heavy},
        )

    def _organization(self, facts: Facts) -> Primitive:
        name = str(facts["maker"] or facts["username"])
        sites = cast("list[str]", facts["website_domains"])
        lists = {"plugins", "themes", "contributes_to", "note"}
        return Organization(
            id=f"{self.provider_id}:maker:{facts['username']}",
            provider=self.provider_id,
            title=name,
            name=name,
            summary=(
                f"{facts['plugins_count']} WordPress plugins with "
                f"{facts['total_installs_band'] or 'an unknown number of'} installs. "
                "A maker may be one person."
            ),
            website=f"https://{sites[0]}" if sites else None,
            url=str(facts["profile_url"]),
            identifiers={"wordpress_username": str(facts["username"])},
            labels=cast("list[str]", facts["top_tags"]),
            attributes={k: v for k, v in facts.items() if k not in lists},
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [WordPressPluginsAdapter(settings, http)]
