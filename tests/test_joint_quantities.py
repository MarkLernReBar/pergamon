"""X4 and X8: a number about a company keeps what it counts, whose it is and how sure it is.

Every test runs the real adapter through the gateway. The websites and registers are made up.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import company_sites, rental_registers
from pergamon.providers.rental_managers import RentalManagersAdapter
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research, SourceResult

Handler = Callable[[httpx.Request], httpx.Response]
Row = dict[str, Any]
FILLER = "<p>Read on to learn how a visit is planned and what happens after the first call.</p>" * 6


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


async def _answers(
    settings: Settings, handler: Handler, provider: str, capability: str, **options: Any
) -> tuple[ExecuteResponse, SourceResult]:
    """The full answer, and the short one that an agent reads."""
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    registry = ProviderRegistry([*company_sites.build_adapters(settings, http)])
    registry = ProviderRegistry([*registry.all(), RentalManagersAdapter(http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    request = {"provider": provider, "capability": capability, "options": options}
    try:
        full = await gateway.execute(ExecuteRequest.model_validate(request), request_id="t")
        asked = RecordsRequest(calls=[RecordCall.model_validate(request)], limit=5)
        short = await Research(registry, gateway, 10).read(asked, "t")
    finally:
        await http.close()
    return full, short.sources[0]


async def _both(
    settings: Settings, handler: Handler, provider: str, capability: str, **options: Any
) -> tuple[Row, list[Row]]:
    """The data of the full answer, and the short records."""
    full, short = await _answers(settings, handler, provider, capability, **options)
    assert isinstance(full.data, dict)
    return full.data, [{"title": r.title, **r.facts} for r in short.records]


async def _site(
    settings: Settings, pages: dict[str, str], title: str = "Example Company", **heads: str
) -> tuple[Row, list[Row]]:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path not in pages:
            return httpx.Response(404, html="<h1>Not found</h1>")
        links = "".join(f"<a href='{path}'>About us</a>" for path in pages)
        head = heads.get(request.url.path.strip("/") or "home", "")
        return httpx.Response(
            200,
            html=f"<html><head><title>{title}</title>{head}</head><body><nav>{links}</nav>"
            f"<main>{pages[request.url.path]}{FILLER}</main></body></html>",
        )

    return await _both(settings, answer, "company-site", "claims.read", domain="acme.example")


def _p(*sentences: str) -> str:
    return "".join(f"<p>{sentence}</p>" for sentence in sentences)


def _stated(data: Row, topic: str) -> list[Row]:
    return [row for row in data["claims"] if row["topic"] == topic and row["status"] == "stated"]


# X4, two numbers for one thing


@pytest.mark.parametrize("first", [14, 8])
async def test_x4_two_counts_of_one_thing_are_both_kept(settings: Settings, first: int) -> None:
    second = 22 - first
    data, records = await _site(
        settings,
        {
            "/": _p(f"We have {first} locations."),
            "/about": _p(f"We operate {second} locations."),
        },
        home="<meta property='article:modified_time' content='2026-06-01T08:00:00Z'>",
        about="<meta property='article:modified_time' content='2024-02-01T08:00:00Z'>",
    )
    claims = _stated(data, "locations")
    assert {(row["low"], row["page_url"], row["page_date"]) for row in claims} == {
        (first, "https://acme.example/", "2026-06-01"),
        (second, "https://acme.example/about", "2024-02-01"),
    }
    (conflict,) = data["disagreements"]
    said = {row["low"]: row for row in conflict["statements"]}
    assert set(said) == {14, 8}
    assert said[first]["quote"] == f"We have {first} locations."
    assert said[second]["quote"] == f"We operate {second} locations."
    # Two page dates do not settle it. Only a date in the sentence itself can.
    assert conflict["dates_differ"] is False
    assert said[14]["page_date"] != said[8]["page_date"]

    # The short records show both numbers too, and each one names the other.
    shown = {row["value"]: row["dimensions"] for row in records if row["metric"] == "locations"}
    assert set(shown) == {14, 8}
    for value, other in ((14, 8), (8, 14)):
        (against,) = shown[value]["disagrees_with"]
        assert against["low"] == other
        assert against["page_url"].startswith("https://acme.example/")


async def test_x4_a_later_count_keeps_both_dates(settings: Settings) -> None:
    data, _ = await _site(
        settings,
        {
            "/": _p("As of March 2026, we operate 8 locations."),
            "/about": _p("As of 2024, we operate 14 locations."),
        },
    )
    (conflict,) = data["disagreements"]
    assert {row["low"]: row["as_of"] for row in conflict["statements"]} == {
        8: "2026-03",
        14: "2024",
    }
    assert conflict["dates_differ"] is True


@pytest.mark.parametrize(
    "words",
    [
        ("We have 14 locations.", "Find us at 14 locations."),
        ("We have 14 locations in 8 states.",),
        ("We have 14 locations.", "In 2019 we operated 8 locations."),
        ("We have 14 locations.", "Our parent company Globex has 140 locations."),
        (
            "Together with our parent company Globex, we have 140 locations.",
            "We have 14 locations.",
        ),
        ("We have 14 locations.", "We have 8 service bays."),
        ("We have 14 locations.", "Serving 8 miles around since 1988.", "Read our 900 reviews."),
    ],
)
async def test_x4_numbers_about_other_things_are_no_conflict(
    settings: Settings, words: tuple[str, ...]
) -> None:
    data, records = await _site(settings, {"/": _p(*words)})
    assert {row["low"] for row in _stated(data, "locations")} == {14}
    assert data["disagreements"] == []
    assert not any("disagrees_with" in (row.get("dimensions") or {}) for row in records)


@pytest.mark.parametrize(
    "words", ["We own 4 trucks and lease 26 trucks.", "We own 4 trucks and finance 26 trucks."]
)
async def test_x4_two_counts_in_one_sentence_are_no_conflict(
    settings: Settings, words: str
) -> None:
    data, _ = await _site(settings, {"/": _p(words)})
    assert data["disagreements"] == [] and 4 in {row["low"] for row in _stated(data, "trucks")}


@pytest.mark.parametrize("first", ["own and manage", "manage and lease", "own and lease"])
async def test_x8_the_second_number_has_only_its_own_relation(
    settings: Settings, first: str
) -> None:
    words = f"We {first} 300 homes and manage 900 homes."
    data, _ = await _site(settings, {"/": _p(words)})
    row = next(row for row in data["claims"] if row["low"] == 900)
    assert row["relation"] in (None, "managed")


@pytest.mark.parametrize(
    ("words", "topic", "status"),
    [
        ("Our members operate 1,200 trucks.", "trucks", "mentions"),
        ("Our members have 14 locations to choose from.", "locations", "stated"),
        ("Our family members run 14 locations.", "locations", "stated"),
        ("Our family-owned affiliate runs 28 trucks.", "trucks", "mentions"),
    ],
)
async def test_x4_members_that_run_things_are_others(
    settings: Settings, words: str, topic: str, status: str
) -> None:
    data, _ = await _site(settings, {"/": _p(words)})
    assert {row["status"] for row in data["claims"] if row["topic"] == topic} == {status}


async def test_x4_years_in_business_keep_their_comparison(settings: Settings) -> None:
    data, _ = await _site(settings, {"/": _p("In business for over 40 years.")})
    assert {row["comparison"] for row in _stated(data, "founded")} == {"more than"}


@pytest.mark.parametrize(
    ("words", "comparison", "low", "high"),
    [
        ("20", "exact", 20, 20),
        ("over 20", "more than", 20, None),
        ("more than 20", "more than", 20, None),
        ("at least 20", "at least", 20, None),
        ("no fewer than 20", "at least", 20, None),
        ("20+", "at least", 20, None),
        ("nearly 20", "nearly", None, 20),
        ("up to 20", "at most", None, 20),
        ("no more than 20", "at most", None, 20),
        ("fewer than 20", "less than", None, 20),
        ("15-25", "range", 15, 25),
        ("15 to 25", "range", 15, 25),
        ("about 20", "about", 20, 20),
    ],
)
async def test_x4_a_bound_is_not_made_exact(
    settings: Settings, words: str, comparison: str, low: int | None, high: int | None
) -> None:
    data, records = await _site(settings, {"/": _p(f"We have {words} locations.")})
    (claim,) = _stated(data, "locations")
    assert (claim["low"], claim["high"]) == (low, high)
    assert claim["comparison"] == comparison
    assert claim["quote"] == f"We have {words} locations."
    shown = next(row["dimensions"] for row in records if row["metric"] == "locations")
    assert shown["comparison"] == comparison
    assert shown["quote"] == claim["quote"]


# X8, owned, managed, licensed and advertised are different facts


async def test_x8_owned_managed_and_advertised_units_stay_apart(settings: Settings) -> None:
    data, records = await _site(
        settings,
        {
            "/": _p("We own 300 apartments.", "We manage 900 apartments."),
            "/about": _p("See our 12 available rentals.", "Our Dayton office manages 220 units."),
        },
        title="Example Property Management",
    )
    kinds = {row["low"]: (row["relation"], row["unit"], row["status"]) for row in data["claims"]}
    assert kinds[300] == ("owned", "apartments", "stated")
    assert kinds[900] == ("managed", "apartments", "stated")
    assert kinds[220][2] == "part"
    assert kinds[12][2] == "mentions"
    office = next(row for row in data["claims"] if row["low"] == 220)
    assert office["scope"] == "Dayton office"
    assert data["disagreements"] == []
    relations = {row["value"]: row["dimensions"].get("relation") for row in records}
    assert (relations[300], relations[900]) == ("owned", "managed")


async def test_x8_two_counts_of_managed_units_do_conflict(settings: Settings) -> None:
    data, _ = await _site(
        settings,
        {"/": _p("We have 1,200 units under management."), "/about": _p("We manage 800 units.")},
    )
    (conflict,) = data["disagreements"]
    assert {row["low"] for row in conflict["statements"]} == {1200, 800}


async def _claim(settings: Settings, sentence: str, topic: str, status: str = "stated") -> Row:
    """The one row of a topic that a sentence gives."""
    data, records = await _site(settings, {"/": _p(sentence)})
    (row,) = (r for r in data["claims"] if r["topic"] == topic)
    assert row["status"] == status, row
    # What the short record says is what the full row says.
    for short in records:
        if short["metric"] == topic:
            for key in ("relation", "scope", "comparison", "as_of"):
                assert short["dimensions"].get(key) == row[key]
    return row


@pytest.mark.parametrize(
    ("sentence", "topic", "relation"),
    [
        # These words tell who owns the company.
        ("Family owned since 1980, we operate 32 trucks.", "trucks", None),
        ("Locally owned and operated, we run 32 trucks.", "trucks", None),
        ("We are a veteran owned firm with 32 trucks.", "trucks", None),
        ("Privately owned, we manage 640 apartments.", "units_managed", "managed"),
        ("We have 12 family owned locations.", "locations", None),
        ("We are owned by our crew and run 32 trucks.", "trucks", None),
        ("We are local, family owned and run 32 trucks.", "trucks", None),
        ("We are based in Ohio and owned by nobody else, and run 32 trucks.", "trucks", None),
        ("We are locally based and owned and operate 32 trucks.", "trucks", None),
        ("Our owners run 32 trucks.", "trucks", None),
        ("Our owners own 32 trucks.", "trucks", None),
        ("Our manager keeps 32 trucks on the road.", "trucks", None),
        # The verb is about something else.
        ("We own our yard and run 32 trucks.", "trucks", None),
        ("We manage freight and own 32 trucks.", "trucks", None),
        ("We lease our office and own 32 trucks.", "trucks", None),
        ("We are a truck leasing company with 32 trucks.", "trucks", None),
        ("We own half of our 32 trucks.", "trucks", None),
        ("We run 32 trucks that we do not own.", "trucks", None),
        ("We run 32 trucks, half of them leased.", "trucks", None),
        # The other side of a lease, and a parent as the owner.
        ("We lease 32 trucks to other carriers.", "trucks", None),
        ("We have 32 trucks, owned by our parent company.", "trucks", None),
        ("Our 12 locations are owned and operated by the Example family.", "locations", None),
        # The company does it to exactly this number.
        ("We own 32 trucks.", "trucks", "owned"),
        ("We own and operate a fleet of 32 trucks.", "trucks", "owned"),
        ("Our 32 trucks are company owned.", "trucks", "owned"),
        ("We run 32 trucks, all leased.", "trucks", "leased"),
        ("We lease 32 trucks from a bank.", "trucks", "leased"),
        ("We own and manage 640 apartments.", "units_managed", "owned and managed"),
        ("We own or manage 640 apartments.", "units_managed", "owned or managed"),
        ("Our team looks after 640 rental homes.", "units_managed", "managed"),
        ("We manage 640 privately owned homes.", "units_managed", "managed"),
        ("We manage 640 homes owned by our clients.", "units_managed", "managed"),
        ("We have 640 units under management.", "units_managed", "managed"),
    ],
)
async def test_x3_x8_a_relation_needs_a_verb_that_governs_the_number(
    settings: Settings, sentence: str, topic: str, relation: str | None
) -> None:
    row = await _claim(settings, sentence, topic)
    assert row["relation"] == relation


async def test_x3_no_word_for_who_owns_the_company_proves_owned_trucks(settings: Settings) -> None:
    kinds = (
        "Family Locally Privately Independently Veteran Woman Minority Employee Student Tribally"
    ).split()
    frames = (
        "{} owned, we run {} trucks.",
        "{} owned and operated, our company has {} trucks.",
        "{} owned and run {} trucks.",
        "We are {} owned and operate {} trucks.",
        "We are small, {} owned and run {} trucks.",
        "As a {} owned company, we have {} trucks.",
        "Our {} owned company keeps {} trucks.",
        "Acme is {}-owned and has a fleet of {} trucks.",
    )
    lines = [f.format(kind, 30) for f in frames for kind in kinds]
    data, _ = await _both(
        settings,
        lambda request: httpx.Response(200, html=f"<title>Acme</title><main>{_p(*lines)}</main>"),
        "company-site",
        "claims.read",
        domain="acme.example",
        limit=80,
    )
    trucks = [row for row in data["claims"] if row["topic"] == "trucks"]
    assert len(trucks) == len(lines)
    assert [row["quote"] for row in trucks if row["relation"]] == []


async def test_x3_the_notes_say_what_null_means(settings: Settings) -> None:
    data, _ = await _site(settings, {"/": _p("Family owned, we run 32 trucks.")})
    note = next(note for note in data["notes"] if "relation" in note)
    assert "Null means not stated and never no" in note
    assert "Family owned tells who owns the company" in note


@pytest.mark.parametrize("title", ["Example Realty Group", "Example Residential", "Example"])
async def test_x8_owned_homes_need_no_word_in_the_title(settings: Settings, title: str) -> None:
    data, _ = await _site(
        settings, {"/": _p("We own 410 apartments.", "We manage 950 apartments.")}, title=title
    )
    assert {(row["low"], row["relation"]) for row in _stated(data, "units_managed")} == {
        (410, "owned"),
        (950, "managed"),
    }
    # Units of what is not said, so the sentence is kept and marked.
    data, _ = await _site(settings, {"/": _p("We own 410 units.")}, title=title)
    (row,) = data["claims"]
    assert (row["status"], row["relation"], row["low"]) == ("mentions", "owned", 410)
    assert "whether these are homes" in row["status_reason"]


@pytest.mark.parametrize(
    ("sentence", "topic", "status"),
    [
        # A group with a parent or a sister counts more than this company.
        ("Together with our parent company, we run 210 trucks.", "trucks", "brand_total"),
        ("Combined with our sister company Globex, we employ 900 people.", "employees",
         "brand_total"),
        ("Working together with our owners, our 45 employees serve Ohio.", "employees", "stated"),
        ("Along with our partners, we operate 14 locations.", "locations", "stated"),
        ("Along with our sister company we serve Ohio, and we run 24 trucks.", "trucks", "stated"),
        # The number at each site is not the total.
        ("Each of our shops has 8 service bays.", "service_bays", "mentions"),
        ("We have 8 service bays at every shop.", "service_bays", "mentions"),
        # It was so once.
        ("Previously, we operated 15 locations.", "locations", "past"),
        ("At our peak, we employed 400 people.", "employees", "past"),
        ("Until 2020, the company operated 15 locations.", "locations", "past"),
        ("Previously known as Globex, we run 28 trucks.", "trucks", "stated"),
        ("We sold all our 28 trucks.", "trucks", "mentions"),
        # Somebody else has them.
        ("We are a franchisee of a brand with 500 locations.", "locations", "mentions"),
        ("Our affiliated company runs 75 trucks.", "trucks", "mentions"),
        ("Our subsidiaries operate 75 trucks.", "trucks", "mentions"),
        ("Our franchisees operate 140 locations.", "locations", "mentions"),
        ("Our 28 trucks are owned by independent drivers.", "trucks", "stated"),
        ("Our 28 trucks are driven by our own drivers.", "trucks", "stated"),
    ],
)  # fmt: skip
async def test_x4_a_number_of_others_or_of_the_past_is_not_the_current_own_one(
    settings: Settings, sentence: str, topic: str, status: str
) -> None:
    await _claim(settings, sentence, topic, status)


@pytest.mark.parametrize(
    ("sentence", "topic", "scope", "status"),
    [
        ("Our Dayton shop has 12 trucks.", "trucks", "Dayton shop", "part"),
        ("Our Head Office employs 40 people.", "employees", "Head Office", "part"),
        ("Our branch in Dayton has 12 trucks.", "trucks", "branch in Dayton", "part"),
        ("We have 12 trucks at our Dayton office.", "trucks", "Dayton office", "part"),
        ("At our Dayton yard, we have 12 trucks.", "trucks", "Dayton yard", "part"),
        ("In Dayton we have 12 trucks.", "trucks", "in Dayton", "stated"),
        ("We run 12 trucks from our Dayton depot.", "trucks", "from Dayton depot", "stated"),
        # The place belongs to another part of the sentence, or is none.
        ("With our new Dayton branch, we now have 15 trucks.", "trucks", None, "stated"),
        ("In May we run 12 trucks.", "trucks", None, "stated"),
        ("Based in Dayton, we run 12 trucks.", "trucks", None, "stated"),
    ],
)
async def test_x4_a_scope_is_the_place_of_the_number(
    settings: Settings, sentence: str, topic: str, scope: str | None, status: str
) -> None:
    row = await _claim(settings, sentence, topic, status)
    assert row["scope"] == scope


@pytest.mark.parametrize(
    ("words", "comparison", "low", "high"),
    [
        (">20 trucks", "more than", 20, None),
        ("<20 trucks", "less than", None, 20),
        ("\u226520 trucks", "at least", 20, None),
        ("20 trucks or more", "at least", 20, None),
        ("20 trucks or fewer", "at most", None, 20),
        ("20 or fewer trucks", "at most", None, 20),
        ("20-plus trucks", "at least", 20, None),
        ("20 trucks or so", "about", 20, 20),
        ("15 up to 25 trucks", "range", 15, 25),
        ("20 trucks", "exact", 20, 20),
    ],
)
async def test_x3_a_bound_behind_the_number_is_not_exact(
    settings: Settings, words: str, comparison: str, low: int | None, high: int | None
) -> None:
    row = await _claim(settings, f"We run {words}.".replace("<", "&lt;"), "trucks")
    assert (row["comparison"], row["low"], row["high"]) == (comparison, low, high)


@pytest.mark.parametrize(
    ("sentence", "day"),
    [
        ("As of 31/3/2026 we have 60 employees.", "2026-03-31"),
        ("As of 3/31/2026 we have 60 employees.", "2026-03-31"),
        # It can be in March or in April, so only the year is sure.
        ("As of 3/4/2026 we have 60 employees.", "2026"),
        ("As of 31/31/2026 we have 60 employees.", "2026"),
        ("As of February 30, 2026 we have 60 employees.", "2026"),
        ("As of 5 May 2026, we have 60 employees.", "2026-05-05"),
        ("We have 60 employees as of June 2026.", "2026-06"),
        ("Our price list is good as of June 2026 and we have 60 employees.", None),
    ],
)
async def test_x4_a_date_is_real_and_belongs_to_the_number(
    settings: Settings, sentence: str, day: str | None
) -> None:
    assert (await _claim(settings, sentence, "employees"))["as_of"] == day


@pytest.mark.parametrize(
    ("first", "second", "values", "scope"),
    [
        ("As a family owned firm, we run 8 trucks.", "We run 14 trucks.", {8, 14}, None),
        ("Our Dayton office manages 220 homes.", "Our Dayton office manages 300 homes.",
         {220, 300}, "Dayton office"),
        ("Our branch in Dayton has 12 trucks.", "Our Dayton branch has 20 trucks.", {12, 20},
         "branch in Dayton"),
        # One site cannot have more than the whole company.
        ("Our Dayton shop has 40 trucks.", "We run 12 trucks.", {40, 12}, None),
        ("Our Dayton shop has 12 trucks.", "Our Columbus shop has 40 trucks.", None, None),
        ("Our Dayton facility manages 220 homes.", "We manage 1,200 homes.", None, None),
        ("We own 8 trucks.", "We run 14 trucks.", None, None),
    ],
)  # fmt: skip
async def test_x4_a_disagreement_is_about_one_scope(
    settings: Settings, first: str, second: str, values: set[int] | None, scope: str | None
) -> None:
    data, records = await _site(settings, {"/": _p(first), "/about": _p(second)})
    named = [r for r in records if (r.get("dimensions") or {}).get("disagrees_with")]
    if values is None:
        assert (data["disagreements"], named) == ([], [])
        return
    (conflict,) = data["disagreements"]
    assert {row["low"] for row in conflict["statements"]} == values
    assert conflict["scope"] == scope
    assert {row["value"] for row in named} == values


def _failing(broken: list[Any], home: bool = False) -> tuple[Handler, list[str]]:
    """A site whose linked pages fail for as long as broken holds something."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(path)
        if broken and (path != "/" or home):
            if isinstance(broken[0], Exception):
                raise broken[0]
            return httpx.Response(broken[0])
        links = "<a href='/about'>About us</a><a href='/portal'>Tenant portal</a>"
        text = _p("We run 32 trucks.") if path == "/about" else ""
        if path == "/portal":
            text = "<a href='https://acmepm.appfolio.com/connect'>Log in</a>"
        return httpx.Response(200, html=f"<title>Acme</title>{links}<main>{text}{FILLER}</main>")

    return answer, asked


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("late"), httpx.ConnectError("no"), 500, 403])
@pytest.mark.parametrize("capability", ["claims.read", "site.software"])
async def test_x5_a_site_with_an_unread_page_is_partial_and_not_kept(
    settings: Settings, failure: Any, capability: str
) -> None:
    broken = [failure]
    handler, _ = _failing(broken)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    registry = ProviderRegistry([*company_sites.build_adapters(settings, http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    call = {
        "provider": "company-site",
        "capability": capability,
        "options": {"domain": "acme.example"},
    }
    request = ExecuteRequest.model_validate(call)
    asked = RecordsRequest(calls=[RecordCall.model_validate(call)], limit=5)
    try:
        first = await gateway.execute(request, request_id="t")
        short = (await Research(registry, gateway, 10).read(asked, "t")).sources[0]
        broken.clear()
        second = await gateway.execute(request, request_id="t")
        third = await gateway.execute(request, request_id="t")
    finally:
        await http.close()
    assert isinstance(first.data, dict) and isinstance(second.data, dict)
    assert first.partial and first.data["status"] == "partly_read"
    assert short.incomplete
    assert not second.provenance.cache_hit
    # A refused page is not asked again for an hour, so the hole stays and stays marked.
    assert second.partial == (failure == 403)
    if failure != 403:
        assert second.data["status"] == "found"
        assert third.provenance.cache_hit


async def test_x5_a_site_that_was_read_whole_is_no_partial_answer(settings: Settings) -> None:
    """A page that does not exist, or that scripts draw, will be no other the next time."""
    full, short = await _answers(
        settings,
        lambda request: httpx.Response(
            200 if request.url.path == "/" else 404,
            html=f"<title>Acme</title><a href='/about'>About us</a><main>{FILLER}</main>",
        ),
        "company-site",
        "claims.read",
        domain="acme.example",
    )
    assert not full.partial and not short.incomplete


async def test_x5_a_refused_site_is_no_complete_answer(settings: Settings) -> None:
    handler, asked = _failing([403], home=True)
    options = {"domain": "acme.example"}
    full, short = await _answers(settings, handler, "company-site", "claims.read", **options)
    assert isinstance(full.data, dict)
    assert full.partial and full.data["status"] == "refused" and full.data["claims"] is None
    assert short.incomplete
    assert asked == ["/"]  # The second call is answered from the refusal held in memory.


OREGON_COLUMNS = (
    "management property location address city zip county scattered status property_type "
    "year_built owner_type total_units"
).split()


def _oregon(*rows: list[object]) -> Handler:
    """The Oregon table, as the portal exports it."""

    def answer(request: httpx.Request) -> httpx.Response:
        chosen = re.split(r" (?:where|order by) ", request.url.params["$query"])[0]
        names = [p.rpartition(" as ")[2] for p in chosen.removeprefix("select ").split(", ")]
        assert len(names) == len(OREGON_COLUMNS)
        text = io.StringIO()
        csv.writer(text).writerows([names, *rows])
        stamp = {"X-SODA2-Truth-Last-Modified": "Tue, 01 Dec 2026 05:00:00 GMT"}
        return httpx.Response(200, text=text.getvalue(), headers=stamp)

    return answer


def _home(manager: str, name: str, city: str, units: object, sites: str = "Single Site") -> Any:
    return [manager, name, f"{name}_{city}", f"1 {name} Way", city, "97000", "Lane", sites,
            "Active", "Multi-Family Residential Rental", "1999", "Non-Profit", units]  # fmt: skip


REGISTER = _oregon(
    _home("Fernhollow Management LLC", "Alder", "Exampleville", 30),
    _home("Fernhollow Management LLC", "Birch", "Exampleville", ""),
    _home("Stonebrook Homes LLC", "Cedar", "Exampleville", ""),
    _home("Quietwater Homes LLC", "Elm", "Exampleville", 100, "Scattered"),
    _home("Quietwater Homes LLC", "Elm", "Otherton", 100, "Scattered"),
)


async def test_x8_a_register_count_says_what_it_covers(settings: Settings) -> None:
    data, records = await _both(
        settings, REGISTER, "rental-managers", "managers.search", registry="oregon"
    )
    rows = {row["manager"]: row for row in data["managers"]}
    fern, stone = rows["Fernhollow Management LLC"], rows["Stonebrook Homes LLC"]
    assert (fern["units_in_register"], fern["units_missing_for"]) == (30, 1)
    assert (fern["role"], fern["count_is"]) == ("manager", "a floor")
    # No published count is not a count of zero.
    assert stone["units_in_register"] is None
    assert (stone["properties_in_register"], stone["units_missing_for"]) == (1, 1)
    assert "does not mean 0 homes" in data["note"]
    assert "never a company total" in data["note"]

    shown = {row["title"]: row for row in records}
    assert "no published unit count" in shown["Stonebrook Homes LLC"]["summary"]
    assert "units_in_register" not in shown["Stonebrook Homes LLC"]
    assert (
        "2 properties with 30 units at 1 of them" in shown["Fernhollow Management LLC"]["summary"]
    )
    for row in shown.values():
        assert "not a company total" in row["summary"]
        assert row["updated_at"].startswith("2026-12-01")


async def test_x8_a_unit_filter_says_how_many_managers_it_could_not_judge(
    settings: Settings,
) -> None:
    data, _ = await _both(
        settings,
        REGISTER,
        "rental-managers",
        "managers.search",
        registry="oregon",
        min_units=50,
    )
    assert [row["manager"] for row in data["managers"]] == ["Quietwater Homes LLC"]
    assert data["managers_without_units_left_out"] == 1
    assert "they may fit" in data["note"]


async def test_x8_a_place_filter_is_named_beside_the_count(settings: Settings) -> None:
    data, records = await _both(
        settings,
        REGISTER,
        "rental-managers",
        "managers.search",
        registry="oregon",
        place="Exampleville",
    )
    assert data["place"] == "Exampleville"
    assert all("Exampleville" in row["summary"] for row in records)


async def test_x8_the_total_of_a_project_is_not_the_units_of_one_site(settings: Settings) -> None:
    """Two sites of 100 each here are one project of 100."""
    data, records = await _both(
        settings,
        REGISTER,
        "rental-managers",
        "managers.properties",
        registry="oregon",
        manager="Quietwater Homes LLC",
    )
    assert data["candidates"][0]["units_in_register"] == 100
    sites = [row for row in records if row.get("address")]
    assert len(sites) == 2
    assert all(row["units"] == 100 and "together" in row["summary"].lower() for row in sites)


@pytest.mark.parametrize(
    ("limits", "shown", "without", "partial_out", "partial_in"),
    [
        # 30 units are known at one of its two properties, so the total can be 50 or more.
        ({"min_units": 50}, ["Quietwater Homes LLC"], 1, 1, 0),
        ({"min_units": 50, "min_properties": 2}, ["Quietwater Homes LLC"], 0, 1, 0),
        ({"max_units": 50}, ["Fernhollow Management LLC"], 1, 0, 1),
        # What is known is enough, or already too much.
        ({"min_units": 20}, ["Quietwater Homes LLC", "Fernhollow Management LLC"], 1, 0, 0),
        ({"max_units": 20}, [], 1, 0, 0),
        (
            {},
            ["Quietwater Homes LLC", "Fernhollow Management LLC", "Stonebrook Homes LLC"],
            0,
            0,
            0,
        ),
    ],
)
async def test_x8_a_unit_filter_names_what_it_judged_on_a_part_of_the_units(
    settings: Settings,
    limits: Row,
    shown: list[str],
    without: int,
    partial_out: int,
    partial_in: int,
) -> None:
    data, _ = await _both(
        settings, REGISTER, "rental-managers", "managers.search", registry="oregon", **limits
    )
    assert [row["manager"] for row in data["managers"]] == shown
    assert data.get("managers_without_units_left_out", 0) == without
    assert data.get("managers_with_partial_units_left_out", 0) == partial_out
    assert data.get("managers_with_partial_units_kept", 0) == partial_in
    assert ("may fit" in data["note"]) is bool(without or partial_out)
    assert ("may be above max_units" in data["note"]) is bool(partial_in)


@pytest.mark.parametrize("where", [{"place": "Exampleville"}, {"zip_code": "97000"}])
async def test_x8_a_project_total_is_not_given_to_the_one_site_in_a_place(
    settings: Settings, where: Row
) -> None:
    far = _home("Quietwater Homes LLC", "Elm", "Otherton", 100, "Scattered")
    far[5] = "97999"
    here = _home("Quietwater Homes LLC", "Elm", "Exampleville", 100, "Scattered")
    data, records = await _both(
        settings,
        _oregon(here, far),
        "rental-managers",
        "managers.properties",
        registry="oregon",
        manager="Quietwater Homes LLC",
        **where,
    )
    (candidate,), (site,) = data["candidates"], data["properties"]
    assert candidate["units_in_register"] is None
    assert (candidate["units_missing_for"], candidate["units_not_split_for"]) == (1, 1)
    assert site["units"] == 100
    assert site["units_are_for"] == "All 2 sites of Elm together, some outside this area"
    assert "units_not_split_for counts" in data["note"]

    company, home = records
    assert "a unit count that cannot be split by place" in company["summary"]
    assert "no published unit count" not in company["summary"]
    assert "some outside this area" in home["units_are_for"]
    assert "some outside this area" in home["summary"]


def _layer(fields: list[str], *rows: Row) -> Handler:
    """A map layer, as ArcGIS sends it."""

    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/query"):
            columns = [{"name": name} for name in ["OBJECTID", *fields]]
            edited = {"dataLastEditDate": 1_766_275_200_000}
            return httpx.Response(200, json={"fields": columns, "editingInfo": edited})
        found = [{"attributes": dict.fromkeys(fields) | row} for row in rows]
        return httpx.Response(200, json={"features": found})

    return answer


def _hud(number: str, name: str, units: int, assisted: int | None, **more: Any) -> Row:
    return {
        "PROPERTY_ID": number,
        "PROPERTY_NAME_TEXT": name,
        "ADDRESS_LINE1_TEXT": f"{number} SAMPLE ST",
        "PLACED_BASE_CITY_NAME_TEXT": "SAMPLETON",
        "STD_ST": "TX",
        "STD_ZIP5": "75001",
        "TOTAL_UNIT_COUNT": units,
        "TOTAL_ASSISTED_UNIT_COUNT": assisted,
        "PROPERTY_CATEGORY_NAME": "Subsidized - No HUD Financing",
        "MGMT_AGENT_ORG_NAME": "Fernhollow Management LLC",
        "MGMT_CONTACT_MAIN_PHN_NBR": "(505) 555-0159 x133",
        "PROPERTY_ON_SITE_PHONE_NUMBER": "505-555-0160",
    } | more


HUD = _layer(
    rental_registers._HUD_FIELDS,
    _hud("1", "OLMO VERDE (RAD PH Conv)", 45, 11),
    _hud("2", "CHERRY KNOLL", 20, None),
    # A small one can carry the name of its owner.
    _hud("3", "ROBERT SAMPLE", 2, 2),
)
HUD_CALL: Row = {"registry": "hud-multifamily", "manager": "Fernhollow Management LLC"}


async def test_x8_units_with_rent_help_stand_beside_all_units(settings: Settings) -> None:
    full, short = await _answers(
        settings, HUD, "rental-managers", "managers.properties", **HUD_CALL
    )
    assert isinstance(full.data, dict)
    row = full.data["properties"][0]
    assert (row["units"], row["assisted_units"]) == (45, 11)
    place = next(item for item in full.primitives if item.id.endswith(":1"))
    assert (place.attributes["units"], place.attributes["assisted_units"]) == (45, 11)
    assert place.attributes["property_type"] == "Subsidized - No HUD Financing"
    assert place.attributes["state"] == "TX"
    record = next(one for one in short.records if one.id.endswith(":1"))
    assert record.facts["summary"] == "45 units in all, and 11 of them have rent help."
    assert "with or without rent help" in str(short.limitations)
    # Where HUD gives no number, none is made up.
    other = next(item for item in full.primitives if item.id.endswith(":2"))
    assert "assisted_units" not in other.attributes and not other.summary


async def test_x8_a_building_keeps_its_name_and_a_withheld_one_is_marked(
    settings: Settings,
) -> None:
    data, records = await _both(settings, HUD, "rental-managers", "managers.properties", **HUD_CALL)
    names = {row["registration_id"]: row.get("property_name") for row in data["properties"]}
    assert names == {"1": "OLMO VERDE (RAD PH Conv)", "2": "CHERRY KNOLL", "3": None}
    marked = {row["registration_id"]: row.get("names_withheld") for row in data["properties"]}
    assert marked == {"1": None, "2": None, "3": ["property_name"]}
    assert "ROBERT" not in str(data)
    assert "At 1 of the properties shown, names are left out" in data["note"]
    assert {"OLMO VERDE (RAD PH Conv)", "CHERRY KNOLL"} <= {row["title"] for row in records}


async def test_x4_an_extension_is_not_a_part_of_the_phone(settings: Settings) -> None:
    data, _ = await _both(settings, HUD, "rental-managers", "managers.properties", **HUD_CALL)
    assert data["candidates"][0]["phones"] == ["505-555-0159"]
    assert {row["phone"] for row in data["properties"]} == {"505-555-0160"}


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("5055550159", "505-555-0159"),
        ("+1 (505) 555-0159", "505-555-0159"),
        ("(505) 555-0159 x133", "505-555-0159"),
        ("505-555-0159 Ext. 133", "505-555-0159"),
        ("505.555.0159 #4", "505-555-0159"),
        ("1-505-555-0159 extension 2", "505-555-0159"),
        # Nobody can tell where these numbers end, so none is given.
        ("505555015921", ""),
        ("505-555-0159 / 505-555-0160", ""),
        ("555-0159", ""),
        ("", ""),
    ],
)
def test_x4_a_phone_is_ten_digits_or_nothing(written: str, read: str) -> None:
    assert rental_registers._digits(written) == read


async def test_x7_a_register_held_in_memory_keeps_the_time_it_was_read(
    settings: Settings,
) -> None:
    """The publisher is down for the second call, so nothing was read again."""
    up = True

    def answer(request: httpx.Request) -> httpx.Response:
        return REGISTER(request) if up else httpx.Response(503)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    registry = ProviderRegistry([RentalManagersAdapter(http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    ask = ExecuteRequest(
        provider="rental-managers",
        capability="managers.search",
        options={"registry": "oregon"},
        cache_ttl_seconds=0,
    )
    try:
        first = await gateway.execute(ask, request_id="t")
        up = False
        second = await gateway.execute(ask, request_id="t")
    finally:
        await http.close()
    assert first.provenance.oldest_read_at is None
    held = second.provenance.oldest_read_at
    assert held is not None and held <= first.provenance.fetched_at
    assert second.data == first.data


# The same rules for another pair of numbers: service bays and locations


async def test_x4_bays_and_locations_are_never_swapped(settings: Settings) -> None:
    """X4 on an unfamiliar pair. Bays are not shops, and the bays of one shop are not all bays."""
    data, records = await _site(
        settings,
        {"/": _p("We operate 14 locations with over 60 service bays."),
         "/about": _p("Our Dayton location has 8 service bays.")},
    )  # fmt: skip
    (places,) = _stated(data, "locations")
    assert (places["low"], places["unit"]) == (14, "locations")
    bays = {row["low"]: row for row in data["claims"] if row["topic"] == "service_bays"}
    assert (bays[60]["comparison"], bays[60]["unit"]) == ("more than", "service bays")
    assert bays[8]["scope"] == "Dayton location"
    assert data["disagreements"] == []
    shown = {row["value"]: row for row in records}
    assert shown[14]["metric"] == "locations"
    assert shown[60]["metric"] == shown[8]["metric"] == "service_bays"
    assert shown[8]["dimensions"]["scope"] == "Dayton location"
