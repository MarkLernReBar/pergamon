from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import wordpress_plugins
from pergamon.providers.wordpress_plugins import build_adapters

TODAY = date(2026, 12, 25)
SEARCH, GET, MAKERS, MAKER = "plugins.search", "plugins.get", "makers.search", "makers.get"
REVIEW = """<div class="review"><h4 class="review-title">Great &amp; easy</h4>
<div data-rating="4"></div><a class="reviewer-name">robin-example</a> on
<span class="review-date">June 1, 2026</span>
<div class="review-body"><p>Works well.</p><p>Fast help.</p></div></div>"""


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(wordpress_plugins, "_today", lambda: TODAY)


def _row(slug: str, name: str, user: str, maker: str, installs: int, **changes: Any) -> dict:
    return {
        "name": name,
        "slug": slug,
        "version": "1.2",
        "author": f'<a href="https://profiles.wordpress.org/{user}/">{maker}</a>',
        "author_profile": f"https://profiles.wordpress.org/{user}/",
        "requires": "6.0",
        "tested": "7.2",
        "requires_php": False,
        "requires_plugins": [],
        "rating": 90,
        "ratings": {"5": 8, "4": 1, "3": 0, "2": 0, "1": 1},
        "num_ratings": 10,
        "support_threads": 5,
        "support_threads_resolved": 3,
        "active_installs": installs,
        "downloaded": installs * 7,
        "last_updated": "2026-12-01 2:03pm GMT",
        "added": "2020-01-02",
        "homepage": f"https://www.{user}.example/plugin",
        "short_description": "Take bookings &amp; payments",
        "download_link": f"https://downloads.wordpress.org/plugin/{slug}.zip",
        "tags": {"booking": "booking"},
        "business_model": False,
        "repository_url": "",
        "commercial_support_url": "",
        "donate_link": "#",
    } | changes


ROWS = [
    _row(
        "slotly",
        "Slotly &#8211; Booking Calendar",
        "slotmakers",
        "Slot Makers Inc.",
        80000,
        business_model="commercial",
        commercial_support_url="https://slotmakers.example/pro",
        tags={"booking": "booking", "crm": "CRM"},
    ),
    _row(
        "old-slots",
        "Old Slots",
        "slotmakers",
        "Slot Makers",
        500,
        last_updated="2019-05-01 9:00am GMT",
        rating=40,
        num_ratings=30,
        homepage="https://wordpress.org/plugins/old-slots/",
    ),
    _row(
        "tiny-form",
        "Tiny Form",
        "cafemaker",
        "Café Maker",
        0,
        num_ratings=0,
        rating=0,
        support_threads=9,
        support_threads_resolved=1,
        added="2026-12-20",
        business_model="community",
        homepage="",
        requires=False,
        tags=[],
    ),
    _row("helped", "Helped Form", "otherteam", "Other Team", 3000, tags={"crm": "crm"}),
]
CONTRIBUTORS = {"slotmakers": ["helped"], "onlyhelps": ["helped"]}
THEME = {
    "name": "Slot Theme",
    "slug": "slot-theme",
    "version": "2.0",
    "author": {"user_nicename": "slotmakers", "author_url": "https://slotmakers.example/"},
    "rating": 100,
    "num_ratings": 2,
    "active_installs": 70,
    "last_updated": "2026-05-24",
    "creation_time": "2025-08-07 10:00:00",
    "description": "A theme",
    "tags": {"blog": "Blog"},
    "is_commercial": True,
    "is_community": False,
    "external_support_url": False,
}
INFO = ROWS[0] | {
    "contributors": {"robin-example": {"display_name": "Robin Example", "avatar": "x"}},
    "sections": {
        "description": "<h3>Plans</h3><p>See <a href='https://slotmakers.example/pricing'>prices"
        "</a><br/>now</p>",
        "faq": "<h4>Is it free?</h4><p>Yes.</p>",
        "changelog": "",
        "reviews": REVIEW,
    },
    "screenshots": {"1": {"src": "https://ps.w.org/slotly/1.png", "caption": "Main &amp; more"}},
    "versions": {"1.0": "x", "1.1": "x", "trunk": "x"},
    "support_url": "https://wordpress.org/support/plugin/slotly/",
    "banners": {"low": "low.png"},
    "icons": {"1x": "logo.png"},
    "language_packs": [{"language": "fr_FR"}, {"language": "de_DE"}],
    "guideline_labels": [],
    "preview_link": "",
}
CLOSED = {
    "error": "closed",
    "name": "Gone Form",
    "slug": "gone-form",
    "description": "This plugin has been closed.",
    "closed": True,
    "closed_date": "2024-02-23",
    "reason_text": "Author Request",
}


class Site:
    """A small WordPress.org that ignores what the real one ignores."""

    def __init__(self) -> None:
        self.rows = list(ROWS)
        self.calls: list[httpx.URL] = []
        self.fail: dict[str, int] = {}
        self.closed = {"gone-form"}
        self.themes = [THEME]
        self.pages: dict[int, list[dict]] | None = None
        self.total: int | None = None
        self.days = {
            (TODAY - timedelta(days=n)).isoformat(): str(10 if n > 28 else 20) for n in range(100)
        }
        self.hot = {"booking": 900, "bookings": 40, "online-store": 50, "booking-calendar": 60}

    def _match(self, ask: httpx.QueryParams) -> list[dict]:
        tag, words, author = (ask.get(f"request[{n}]") for n in ("tag", "search", "author"))
        if author:
            helped = CONTRIBUTORS.get(author, [])
            return [
                r
                for r in self.rows
                if r["author_profile"].endswith(f"/{author}/") or r["slug"] in helped
            ]
        rows = self.rows
        if tag:
            rows = [r for r in rows if tag in r["tags"]]
        if words:
            text = [w.lower() for w in words.split()]
            rows = [r for r in rows if all(w in str(r).lower() for w in text)]
        return rows

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url)
        ask, path = request.url.params, request.url.path
        for part, status in self.fail.items():
            if part in str(request.url):
                return httpx.Response(status, json={"error": "no"})
        assert request.url.host == "api.wordpress.org"
        action = ask.get("action", "")
        if path.endswith("downloads.php"):
            return httpx.Response(200, json=self.days)
        if path.startswith("/stats/plugin/1.0/"):
            return httpx.Response(200, json={"1.2": 60.0, "1.1": 39.996, "other": 0.004})
        if action == "hot_tags":
            return httpx.Response(
                200, json={t: {"name": t, "slug": t, "count": n} for t, n in self.hot.items()}
            )
        if action == "plugin_information":
            slug = ask["request[slug]"]
            if slug in self.closed:
                return httpx.Response(404, json=CLOSED | {"slug": slug})
            if slug == "slotly":
                return httpx.Response(200, json=INFO)
            return httpx.Response(404, json={"error": "Plugin not found."})
        if action == "query_themes":
            rows = self.themes if ask["request[author]"] == "slotmakers" else []
            return httpx.Response(200, json={"info": {"results": len(rows)}, "themes": rows})
        rows, page = self._match(ask), int(ask["request[page]"])
        total = self.total if self.total is not None else len(rows)
        if self.pages is not None:
            rows = self.pages.get(page, [])
        return httpx.Response(200, json={"info": {"results": total}, "plugins": rows})

    def lists(self) -> list[httpx.QueryParams]:
        return [u.params for u in self.calls if u.params.get("action") == "query_plugins"]


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def ask(site: Site, settings: Settings):
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]

    async def run(capability: str, **options: object):
        return await call_adapter(adapter, capability, options)

    yield run
    await http.close()


def _slugs(result: Any) -> list[str]:
    return [row["slug"] for row in result.data["plugins"]]


async def test_a_tag_search_returns_every_field(ask, site) -> None:
    result = await ask(SEARCH, tag="Booking")
    sent = site.lists()[0]
    assert sent["request[tag]"] == "booking"
    assert sent["request[per_page]"] == "250"
    assert sent["request[fields][business_model]"] == "1"
    assert sent["request[fields][description]"] == "0"
    assert _slugs(result) == ["slotly", "old-slots"]
    row = result.data["plugins"][0]
    assert row == {
        "name": "Slotly \u2013 Booking Calendar",
        "slug": "slotly",
        "url": "https://wordpress.org/plugins/slotly/",
        "maker": "Slot Makers Inc.",
        "maker_username": "slotmakers",
        "maker_profile_url": "https://profiles.wordpress.org/slotmakers/",
        "website": "https://www.slotmakers.example/plugin",
        "website_domain": "slotmakers.example",
        "summary": "Take bookings & payments",
        "active_installs": 80000,
        "installs_band": "80,000+",
        "rating": 4.5,
        "ratings_count": 10,
        "ratings_by_stars": {"5": 8, "4": 1, "3": 0, "2": 0, "1": 1},
        "support_threads": 5,
        "support_threads_resolved": 3,
        "open_support_threads": 2,
        "last_updated": "2026-12-01",
        "days_since_update": 24,
        "possibly_abandoned": False,
        "added": "2020-01-02",
        "business_model": "commercial",
        "paid_support_url": "https://slotmakers.example/pro",
        "code_url": None,
        "donate_url": None,
        "downloads_all_time": 560000,
        "version": "1.2",
        "requires_wordpress": "6.0",
        "requires_php": None,
        "tested_up_to_wordpress": "7.2",
        "needs_plugins": [],
        "tags": ["booking", "CRM"],
        "download_url": "https://downloads.wordpress.org/plugin/slotly.zip",
    }
    assert result.data["plugins"][1]["possibly_abandoned"] is True
    assert result.data["plugins"][1]["website_domain"] is None
    assert result.data["total"] == result.page.total == 2
    assert result.page.next_cursor is None
    assert "rounded bands" in result.data["note"]
    assert "maker may be one person" in result.data["note"]
    assert "missing" not in result.data["note"]
    assert "request%5Btag%5D=booking" in result.source_urls[0]
    item = result.primitives[0]
    assert (item.kind, item.id) == ("product", "wordpress-plugins:plugin:slotly")
    assert (item.brand, item.rating, item.labels) == ("Slot Makers Inc.", 4.5, ["booking", "CRM"])
    assert item.updated_at.date() == date(2026, 12, 1)
    assert item.attributes["active_installs"] == 80000


async def test_similar_tags_come_with_their_size(ask, site) -> None:
    result = await ask(SEARCH, tag="booking")
    assert result.data["asked"]["similar_tags"] == [
        {"tag": "bookings", "plugins": 40},
        {"tag": "booking-calendar", "plugins": 60},
    ]
    site.rows.append(_row("shop", "Shop", "shopco", "Shop Co", 10, tags={"online-store": "x"}))
    found = await ask(SEARCH, tag="OnlineStores")
    assert _slugs(found) == ["shop"]
    assert found.data["asked"]["tag"] == "online-store"
    assert "No plugin has the tag onlinestores, so online-store was used." in found.data["note"]


async def test_similar_tags_may_fail_without_losing_the_answer(ask, site) -> None:
    site.fail = {"hot_tags": 403}
    result = await ask(SEARCH, tag="booking")
    assert result.data["count"] == 2
    assert "similar tags could not be read" in result.data["note"]


async def test_words_leave_out_plugin_and_wordpress(ask, site) -> None:
    result = await ask(SEARCH, query="tiny plugins for WordPress")
    assert site.lists()[0]["request[search]"] == "tiny"
    assert site.lists()[0]["request[per_page]"] == "100"
    row = result.data["plugins"][0]
    assert row["installs_band"] == "fewer than 10"
    assert (row["rating"], row["website"], row["requires_wordpress"]) == (None, None, None)
    assert (row["tags"], row["business_model"]) == ([], "community")
    await ask(SEARCH, query="wordpress plugin")
    assert site.lists()[1]["request[search]"] == "wordpress plugin"


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("Plugin Check", "Plugin Check"),
        ("WordPress Importer", "WordPress Importer"),
        ("plugin organizer", "plugin organizer"),
        ("CRM plugin", "CRM"),
        ("CRM WordPress Plugins", "CRM"),
        ("CRM for WordPress", "CRM"),
        ("Plugin Check plugin", "Plugin Check"),
        ("plugins for WordPress", "plugins for WordPress"),
        ("C++", "C++"),
    ],
)
async def test_only_a_generic_ending_is_left_out(ask, site, typed, sent) -> None:
    result = await ask(SEARCH, query=typed)
    assert site.lists()[0]["request[search]"] == result.data["asked"]["search"] == sent


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("\u0435\u043a\u0432\u0430\u0439\u0440\u0438\u043d\u0433",) * 2,
        ("\u0421\u0430\u0438\u0306\u0442", "\u0441\u0430\u0439\u0442"),
        ("\u30d6\u30ed\u30b0",) * 2,
        ("\u092c\u0941\u0915\u093f\u0902\u0917",) * 2,
        ("Cr\u00e9ation d'\u00c9v\u00e9nements", "creation-devenements"),
    ],
)
async def test_a_tag_keeps_the_letters_of_its_script(ask, site, typed, sent) -> None:
    await ask(SEARCH, tag=typed)
    assert site.lists()[0]["request[tag]"] == sent


async def test_a_short_tag_suggests_only_whole_parts(ask, site) -> None:
    site.hot = {"email": 900, "ai-chatbot": 80, "openai": 60, "airbnb": 50, "crm": 40}
    result = await ask(SEARCH, tag="AI")
    assert result.data["asked"]["similar_tags"] == [{"tag": "ai-chatbot", "plugins": 80}]
    assert "larger than the list a tag gives" in result.data["note"]
    result = await ask(SEARCH, tag="crmm")
    assert result.data["asked"]["similar_tags"] == [{"tag": "crm", "plugins": 40}]


async def test_every_business_model_is_passed_on(ask, site) -> None:
    site.rows[1] = site.rows[1] | {"business_model": "canonical"}
    site.rows[3] = site.rows[3] | {"business_model": "sponsored"}
    rows = (await ask(SEARCH)).data["plugins"]
    models = ["commercial", "canonical", "community", "sponsored"]
    assert [row["business_model"] for row in rows] == models
    assert _slugs(await ask(SEARCH, business_model="canonical")) == ["old-slots"]
    assert _slugs(await ask(SEARCH, business_model="not_stated")) == []


async def test_the_ceiling_of_a_word_search_is_not_a_total(ask, site) -> None:
    site.total = 10_000
    site.pages = {n: _many((n - 1) * 100, n * 100) for n in range(1, 101)}
    result = await ask(SEARCH, query="payments", limit=5)
    assert (result.data["total"], result.page.total) == (None, None)
    assert "10,000 or more matches exist" in result.data["note"]
    result = await ask(SEARCH, query="payments", sort="rating")
    assert result.data["total"] is None
    assert "Only the first 500 of 10,000 or more matches were read" in result.data["note"]
    result = await ask(SEARCH, limit=5)
    assert result.data["total"] == 10_000


async def test_links_keep_their_ampersands(ask, site, monkeypatch) -> None:
    link = "https://pay.example/?n=1&currency_code=USD&copy=2"
    written = link.replace("&", "&#038;", 1)
    names = ("homepage", "donate_link", "commercial_support_url", "repository_url")
    site.rows[0] = site.rows[0] | dict.fromkeys(names, written)
    row = (await ask(SEARCH)).data["plugins"][0]
    for name in ("website", "donate_url", "paid_support_url", "code_url"):
        assert row[name] == link
    text = {"description": f'<a href="{written}">Buy &amp; go</a>'}
    monkeypatch.setitem(INFO, "sections", text)
    data = (await ask(GET, plugin="slotly")).data
    assert data["description_links"] == [{"text": "Buy & go", "url": link}]


async def test_every_description_link_is_listed(ask, monkeypatch) -> None:
    text = "".join(f'<a href="https://slotmakers.example/{n}">{n}</a>' for n in range(90))
    monkeypatch.setitem(INFO, "sections", {"description": text})
    assert len((await ask(GET, plugin="slotly")).data["description_links"]) == 90


@pytest.mark.parametrize(
    ("options", "slugs"),
    [
        ({"min_installs": 500}, ["slotly", "old-slots", "helped"]),
        ({"max_installs": 500}, ["old-slots", "tiny-form"]),
        ({"business_model": "commercial"}, ["slotly"]),
        ({"business_model": "not_stated"}, ["old-slots", "helped"]),
        ({"min_rating": 2}, ["slotly", "old-slots", "helped"]),
        ({"min_rating": 4.5}, ["slotly", "helped"]),
        ({"min_open_threads": 8}, ["tiny-form"]),
        ({"updated_since": "2026-12-01"}, ["slotly", "tiny-form", "helped"]),
        ({"not_updated_since": "2026-12-01"}, ["old-slots"]),
        ({"added_since": "2026-12-20"}, ["tiny-form"]),
    ],
)
async def test_each_filter(ask, options, slugs) -> None:
    assert _slugs(await ask(SEARCH, **options)) == slugs


@pytest.mark.parametrize(
    ("sort", "first"),
    [
        ("installs", ["slotly", "helped"]),
        ("newest", ["tiny-form", "slotly"]),
        ("recently_updated", ["tiny-form", "slotly"]),
        ("longest_without_update", ["old-slots", "slotly"]),
        ("rating", ["slotly", "helped"]),
        ("open_threads", ["tiny-form", "slotly"]),
    ],
)
async def test_each_order(ask, site, sort, first) -> None:
    site.rows[2] = site.rows[2] | {"last_updated": "2026-12-24 1:00am GMT"}
    result = await ask(SEARCH, sort=sort, limit=2)
    assert _slugs(result) == first
    assert result.page.next_cursor == "2"


async def test_without_words_it_lists_popular_or_new_plugins(ask, site) -> None:
    await ask(SEARCH)
    await ask(SEARCH, sort="newest")
    await ask(SEARCH, added_since="2026-01-01")
    assert [s["request[browse]"] for s in site.lists()] == ["popular", "new"]


async def test_new_plugins_are_complete_once_older_ones_appear(ask, site) -> None:
    site.total = 84_000
    site.pages = {1: [ROWS[2], ROWS[0]]}
    result = await ask(SEARCH, added_since="2026-12-01", sort="installs")
    assert _slugs(result) == ["tiny-form"]
    assert len(site.lists()) == 1
    assert result.data["total"] == 1
    assert "missing" not in result.data["note"]


def _many(first: int, last: int) -> list[dict]:
    return [_row(f"p{n}", f"P {n}", f"u{n}", f"M {n}", 0) for n in range(first, last)]


async def test_it_reads_only_the_pages_it_needs(ask, site) -> None:
    site.total = 2_000
    site.pages = {n: _many((n - 1) * 100, n * 100) for n in range(1, 21)}
    result = await ask(SEARCH, query="form", limit=5)
    assert len(site.lists()) == 1
    assert (result.data["total"], result.page.next_cursor) == (2_000, "5")
    assert "Only the first" not in result.data["note"]
    full = await ask(SEARCH, query="form", limit=100)
    assert full.page.next_cursor == "100"
    second = await ask(SEARCH, query="form", limit=5, offset=98)
    assert _slugs(second) == ["p98", "p99", "p100", "p101", "p102"]
    assert [s["request[page]"] for s in site.lists()] == ["1", "2"]
    whole = await ask(SEARCH, query="form", sort="rating", min_installs=0)
    assert [s["request[page]"] for s in site.lists()] == ["1", "2", "3", "4", "5"]
    assert whole.data["total"] is None
    assert "Only the first 500 of 2,000 matches were read" in whole.data["note"]


async def test_plugins_lost_between_pages_are_reported(ask, site) -> None:
    site.total = 500
    site.pages = {1: _many(0, 250), 2: [*_many(240, 480), *_many(480, 490)]}
    result = await ask(SEARCH, tag="booking", sort="installs")
    assert result.data["total"] is not None
    assert "repeated 10 plugins" in result.data["note"]
    assert "largest repeated one has fewer than 10 installs" in result.data["note"]
    makers = await ask(MAKERS, tag="booking")
    assert makers.data["total"] is None
    assert "repeated 10 plugins" in makers.data["note"]


async def test_empty_answers_say_why(ask) -> None:
    nothing = await ask(SEARCH, query="zzqq")
    assert (nothing.data["count"], nothing.data["total"]) == (0, 0)
    assert "has no plugin for these words or this tag" in nothing.data["note"]
    filtered = await ask(SEARCH, tag="booking", min_installs=90_000, min_rating=1)
    assert "2 plugins were read and none passed min_installs, min_rating." in filtered.data["note"]
    skipped = await ask(SEARCH, tag="booking", offset=50)
    assert "offset skips all 2 results." in skipped.data["note"]
    stale = await ask(SEARCH, query="form", not_updated_since="2020-01-01")
    assert "Use tag to see those." in stale.data["note"]


async def test_downloads_trend_compares_whole_weeks(ask, site) -> None:
    result = await ask(SEARCH, tag="booking", downloads_trend=True, limit=1)
    assert result.data["plugins"][0]["downloads"] == {
        "trend": "growing",
        "last_28_days": 560,
        "previous_28_days": 280,
        "change_percent": 100.0,
        "last_day": "2026-12-24",
    }
    assert "updates by sites" in result.data["note"]
    assert "slug=slotly&limit=180" in result.source_urls[-1]


@pytest.mark.parametrize(
    ("days", "trend", "recent"),
    [
        ({}, "no_full_day_yet", None),
        ({n: 9 for n in range(1)}, "no_full_day_yet", None),
        ({n: 9 for n in range(1, 40)}, "too_new_to_compare", 252),
        ({n: 9 if n > 28 else 0 for n in range(1, 60)}, "shrinking", 0),
        ({n: 9 for n in range(1, 57)}, "steady", 252),
        ({n: 0 if n > 28 else 9 for n in range(1, 60)}, "no_downloads_before", 252),
    ],
)
async def test_every_trend(ask, site, days, trend, recent) -> None:
    site.days = {(TODAY - timedelta(days=n)).isoformat(): str(c) for n, c in days.items()} or []
    downloads = (await ask(GET, plugin="slotly")).data["downloads"]
    assert (downloads["trend"], downloads.get("last_28_days")) == (trend, recent)


async def test_author_keeps_only_the_plugins_the_maker_owns(ask, site) -> None:
    result = await ask(SEARCH, author="slot makers")
    assert _slugs(result) == ["slotly", "old-slots"]
    assert result.data["asked"]["author"] == "slotmakers"
    assert result.data["total"] == 2
    assert _slugs(await ask(SEARCH, author="slotmakers", query="calendar")) == ["slotly"]
    assert _slugs(await ask(SEARCH, author="slotmakers", tag="C.R.M.")) == ["slotly"]


@pytest.mark.parametrize(
    ("query", "slugs"),
    [
        ("ai", ["helper-ai"]),
        ("form", ["mailer"]),
        ("e-commerce", ["mailer"]),
        ("WordPress mailer plugin", ["mailer"]),
        ("commerce helper", []),
    ],
)
async def test_words_with_an_author_match_whole_words(ask, site, query, slugs) -> None:
    site.rows = [
        _row("mailer", "Mailer", "m", "M", 20, short_description="Daily email forms. Ecommerce"),
        _row("helper-ai", "Helper", "m", "M", 10, short_description="Writes with AI"),
    ]
    assert _slugs(await ask(SEARCH, author="m", query=query)) == slugs


async def test_the_typed_name_comes_first_for_an_author(ask, site) -> None:
    site.rows = [
        _row("theme-check", "Theme Check", "m", "M", 20),
        _row("plugin-check", "Plugin Check", "m", "M", 10),
    ]
    found = await ask(SEARCH, author="m", query="Plugin Check")
    assert _slugs(found) == ["plugin-check", "theme-check"]


async def test_an_author_without_plugins_is_explained(ask) -> None:
    result = await ask(SEARCH, author="onlyhelps")
    assert result.data["count"] == 0
    assert "This account owns no plugin." in result.data["note"]


async def test_get_returns_the_whole_profile(ask, site) -> None:
    result = await ask(GET, plugin="slotly", daily_downloads=2, include_text=True)
    data = result.data
    assert (data["status"], data["matched_on"], data["active_installs"]) == ("open", "slug", 80000)
    assert data["contributors"] == [
        {
            "username": "robin-example",
            "name": "Robin Example",
            "profile_url": None,
            "label": "WordPress.org account, usually a person",
        }
    ]
    assert data["description"] == "Plans\nSee prices\nnow"
    assert data["description_links"] == [
        {"text": "prices", "url": "https://slotmakers.example/pricing"}
    ]
    assert data["recent_reviews"] == [
        {
            "title": "Great & easy",
            "stars": 4,
            "date": "June 1, 2026",
            "text": "Works well.\nFast help.",
            "reviewer": "robin-example",
            "reviewer_label": "WordPress.org account, usually a person",
        }
    ]
    assert data["screenshots"][0]["caption"] == "Main & more"
    assert (data["logo_url"], data["banner_url"]) == ("logo.png", "low.png")
    assert data["languages"] == ["de_DE", "fr_FR"]
    assert data["past_versions_count"] == 2
    assert data["percent_of_sites_by_version"] == {"1.2": 60.0, "1.1": 40.0, "other": 0.0}
    assert data["daily_downloads"] == {"2026-12-24": 20, "2026-12-25": 20}
    assert (data["faq"], data["changelog"]) == ("Is it free?\nYes.", None)
    assert "Contributors and reviewers are people." in data["note"]
    assert len(result.source_urls) == 3
    assert "contributors" not in result.primitives[0].attributes
    short = (await ask(GET, plugin="slotly")).data
    assert "daily_downloads" not in short
    assert "faq" not in short


@pytest.mark.parametrize(
    ("typed", "matched"),
    [
        ("SLOTLY", "slug"),
        ("https://de.wordpress.org/plugins/slotly/#reviews", "slug"),
        ("Slotly - Booking Calendar", "name"),
        ("Slotly: Booking  calendar", "name"),
        ("Slotly plugin for WordPress", "name"),
        ("https://wordpress.org/support/plugin/slotly/", "slug"),
        ("https://downloads.wordpress.org/plugin/slotly.5.3.zip", "slug"),
    ],
)
async def test_get_finds_a_plugin_however_it_is_typed(ask, site, typed, matched) -> None:
    site._match = lambda _: ROWS  # type: ignore[method-assign]
    data = (await ask(GET, plugin=typed)).data
    assert (data["slug"], data["matched_on"]) == ("slotly", matched)


async def test_the_most_used_plugin_wins_a_shared_name(ask, site) -> None:
    copy = _row("slotly-copy", "Slotly Booking Calendar", "copycat", "Copy Cat", 10)
    site._match = lambda _: [copy, *ROWS]  # type: ignore[method-assign]
    assert (await ask(GET, plugin="Slotly booking calendar")).data["slug"] == "slotly"


async def test_a_closed_plugin_is_an_answer(ask) -> None:
    result = await ask(GET, plugin="gone form")
    assert result.data["status"] == "closed"
    assert result.data["closed_date"] == "2024-02-23"
    assert result.data["closed_reason"] == "Author Request"
    assert "no longer publishes its installs" in result.data["note"]
    assert "No open plugin has this in its name." in result.data["note"]
    assert result.primitives[0].summary == "This plugin has been closed."


async def test_a_closed_slug_does_not_hide_a_live_plugin_of_that_name(ask, site) -> None:
    site.closed = {"tiny", "slot", "form"}
    result = await ask(GET, plugin="Slot")
    assert (result.data["status"], result.data["slug"]) == ("closed", "slot")
    note = result.data["note"]
    assert "name are slotly (Slotly \u2013 Booking Calendar), old-slots (Old Slots)." in note
    site.rows[0] = site.rows[0] | {"name": "Slot | Booking Calendar"}
    result = await ask(GET, plugin="https://wordpress.org/plugins/slot/")
    assert result.data["status"] == "closed"


async def test_a_live_plugin_is_returned_when_its_name_is_a_closed_slug(ask, site) -> None:
    site.closed = {"bookly"}
    site.rows[0] = site.rows[0] | {"name": "Bookly &#8211; Booking Calendar"}
    data = (await ask(GET, plugin="Bookly")).data
    assert (data["status"], data["slug"], data["matched_on"]) == ("open", "slotly", "name")
    assert "Another plugin, with the slug bookly, is closed." in data["note"]


async def test_a_missing_plugin_names_the_closest(ask) -> None:
    with pytest.raises(ResourceNotFound, match=r"tiny-form \(Tiny Form\)"):
        await ask(GET, plugin="tiny")
    with pytest.raises(ResourceNotFound, match="nothing close"):
        await ask(GET, plugin="zz qq")
    with pytest.raises(ResourceNotFound, match="slug not-there"):
        await ask(GET, plugin="https://wordpress.org/plugins/not-there/")
    with pytest.raises(InvalidOptions):
        await ask(GET, plugin="!!")


async def test_get_survives_a_broken_counter(ask, site) -> None:
    site.fail = {"/stats/": 403}
    data = (await ask(GET, plugin="slotly", daily_downloads=5)).data
    assert data["downloads"] == {"trend": "not_available"}
    assert data["percent_of_sites_by_version"] is None
    assert "daily download counts could not be read" in data["note"]
    assert "share of sites by version could not be read" in data["note"]


async def test_makers_are_ranked_by_installs_of_matching_plugins(ask) -> None:
    result = await ask(MAKERS, tag="booking")
    maker = result.data["makers"][0]
    assert result.data["count"] == result.data["total"] == 1
    assert (maker["maker"], maker["username"]) == ("Slot Makers Inc.", "slotmakers")
    assert (maker["plugins_count"], maker["total_installs"]) == (2, 80500)
    assert maker["average_rating"] == 2.6
    assert (maker["support_threads"], maker["open_support_threads"]) == (10, 4)
    assert (maker["commercial_plugins"], maker["possibly_abandoned_plugins"]) == (1, 1)
    assert maker["website_domains"] == ["slotmakers.example"]
    assert maker["last_updated"] == "2026-12-01"
    assert [p["slug"] for p in maker["plugins"]] == ["slotly", "old-slots"]
    assert result.primitives[0].kind == "organization"
    assert result.primitives[0].website == "https://slotmakers.example"
    assert "counted twice" in result.data["note"]


@pytest.mark.parametrize(
    ("options", "first"),
    [
        ({}, ["slotmakers", "otherteam", "cafemaker"]),
        ({"sort": "plugins"}, ["slotmakers", "otherteam", "cafemaker"]),
        ({"sort": "open_threads"}, ["cafemaker", "slotmakers", "otherteam"]),
        ({"min_total_installs": 3000}, ["slotmakers", "otherteam"]),
        ({"business_model": "community"}, ["cafemaker"]),
        ({"sort": "recently_updated", "limit": 1}, ["slotmakers"]),
        ({"offset": 1, "limit": 1}, ["otherteam"]),
    ],
)
async def test_maker_orders_and_filters(ask, options, first) -> None:
    result = await ask(MAKERS, **options)
    assert [m["username"] for m in result.data["makers"]] == first


async def test_empty_maker_answers_say_why(ask) -> None:
    note = (await ask(MAKERS, tag="booking", min_total_installs=90_000)).data["note"]
    assert "2 plugins fit and no maker reaches min_total_installs." in note
    note = (await ask(MAKERS, tag="booking", min_installs=90_000)).data["note"]
    assert "2 plugins were read and none passed min_installs." in note
    note = (await ask(MAKERS, tag="booking", offset=9)).data["note"]
    assert "offset skips all 1 makers." in note


@pytest.mark.parametrize(
    "typed",
    [
        "slotmakers",
        "SLOT-MAKERS",
        "Slot Makers, Inc.",
        "Slot Makers B.V.",
        "Slot Makers GmbH & Co. KG",
        "Team Slot Makers",
        "https://profiles.wordpress.org/slotmakers/",
    ],
)
async def test_a_maker_is_found_however_it_is_typed(ask, typed) -> None:
    data = (await ask(MAKER, maker=typed)).data
    assert data["username"] == "slotmakers"
    assert (data["maker"], data["plugins_count"]) == ("Slot Makers Inc.", 2)
    assert data["names_used"] == ["Slot Makers", "Slot Makers Inc."]
    assert data["contributes_to"] == [
        {"name": "Helped Form", "slug": "helped", "maker": "Other Team"}
    ]
    assert (data["themes_count"], data["theme_installs"]) == (1, 70)
    assert data["themes"][0]["business_model"] == "commercial"
    assert data["themes"][0]["added"] == "2025-08-07"
    assert data["theme_websites"] == ["https://slotmakers.example/"]


async def test_the_biggest_account_wins_a_shared_maker_name(ask, site) -> None:
    site.rows.append(_row("fan", "Slot Makers fan", "slot-makers", "A Fan", 10))
    result = await ask(MAKER, maker="Slot Makers", limit=1)
    assert result.data["username"] == "slotmakers"
    assert result.data["other_makers_with_this_name"] == [
        {"username": "slot-makers", "name": "A Fan"}
    ]
    assert "Other accounts use this name too." in result.data["note"]
    assert "plugins lists 1 of 2, most installs first. Raise limit for more." in result.data["note"]


async def test_cut_lists_of_a_maker_are_reported(ask, site, monkeypatch) -> None:
    monkeypatch.setattr(wordpress_plugins, "_HELPED", 1)
    site.themes = [THEME, THEME | {"slug": "big-theme", "active_installs": 9000}]
    site.rows.append(_row("helped-more", "Helped More", "otherteam", "Other Team", 9000))
    monkeypatch.setitem(CONTRIBUTORS, "slotmakers", ["helped", "helped-more"])
    data = (await ask(MAKER, maker="slotmakers", limit=1)).data
    assert [theme["slug"] for theme in data["themes"]] == ["big-theme"]
    assert [row["slug"] for row in data["contributes_to"]] == ["helped-more"]
    assert (data["themes_count"], data["theme_installs"]) == (2, 9070)
    assert "themes lists 1 of 2, most installs first." in data["note"]
    assert "contributes_to lists 1 of 2, most installs first." in data["note"]
    data = (await ask(MAKER, maker="slotmakers", limit=2)).data
    assert (len(data["themes"]), len(data["contributes_to"])) == (2, 2)
    assert " lists 1 of" not in data["note"]


async def test_accents_do_not_matter(ask, site) -> None:
    await ask(SEARCH, tag="R\u00e9servation Pro")
    assert site.lists()[0]["request[tag]"] == "reservation-pro"
    assert (await ask(MAKER, maker="Cafe maker")).data["maker"] == "Café Maker"


async def test_an_account_that_only_helps(ask, site) -> None:
    result = await ask(MAKER, maker="onlyhelps")
    assert (result.data["plugins_count"], result.data["contributes_to_count"]) == (0, 1)
    assert "This account owns no plugin." in result.data["note"]


async def test_a_missing_maker_names_close_ones(ask) -> None:
    with pytest.raises(ResourceNotFound, match=r"Slot Makers Inc. \(slotmakers\)"):
        await ask(MAKER, maker="slot")
    with pytest.raises(ResourceNotFound, match="nobody-here has no plugins"):
        await ask(MAKER, maker="https://profiles.wordpress.org/nobody-here")
    with pytest.raises(InvalidOptions):
        await ask(MAKER, maker="...")


async def test_themes_may_fail_without_losing_the_maker(ask, site) -> None:
    site.fail = {"query_themes": 403}
    result = await ask(MAKER, maker="slotmakers")
    assert result.data["plugins_count"] == 2
    assert "themes could not be read" in result.data["note"]


async def test_publisher_errors_are_not_empty_answers(ask, site) -> None:
    site.fail = {"query_plugins": 403}
    with pytest.raises(UpstreamError, match="403"):
        await ask(SEARCH, tag="booking")
    site.fail = {"plugin_information": 500}
    with pytest.raises(UpstreamError, match="500"):
        await ask(GET, plugin="slotly")
    site.fail = {}
    site.pages, site.total = {1: "broken"}, 1  # type: ignore[dict-item]
    with pytest.raises(UpstreamError, match="Expected array"):
        await ask(SEARCH, tag="booking")


async def test_a_repeated_question_is_not_asked_twice(ask, site) -> None:
    await ask(SEARCH, tag="booking")
    await ask(MAKERS, tag="booking")
    assert len(site.calls) == 2


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"limit": 101}),
        (SEARCH, {"offset": 1001}),
        (SEARCH, {"min_installs": 5, "max_installs": 4}),
        (SEARCH, {"updated_since": "2026-01-01", "not_updated_since": "2026-01-01"}),
        (SEARCH, {"downloads_trend": True, "limit": 11}),
        (SEARCH, {"query": "???"}),
        (SEARCH, {"tag": "--"}),
        (SEARCH, {"min_rating": 5.1}),
        (SEARCH, {"host": "example.org"}),
        (GET, {"plugin": ""}),
        (GET, {"plugin": "x", "daily_downloads": 181}),
        (MAKERS, {"limit": 0}),
        (MAKER, {"maker": "x", "limit": 251}),
    ],
)
async def test_bad_options_are_refused(ask, site, capability, options) -> None:
    with pytest.raises(ValidationError):
        await ask(capability, **options)
    assert site.calls == []


def test_every_operation_is_described(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    assert {c.id for c in adapter.descriptor.capabilities} == adapter.primitive_capabilities()
    assert "Disallow: /" in (adapter.descriptor.license or "")


async def test_themes_that_could_not_be_read_are_not_counted_as_none(ask, site) -> None:
    site.fail["query_themes"] = 403
    result = await ask(MAKER, maker="slotmakers")
    assert (result.data["themes_count"], result.data["theme_installs"]) == (None, None)
    assert result.data["plugins_count"] == 2 and "themes could not be read" in result.data["note"]
