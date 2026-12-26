from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.startup_directory import build_adapters

BASE = "/yc-oss/api/main/"
SF = "San Francisco, CA, USA"
US = ["United States of America", "America / Canada"]
SEARCH = "companies.search"
GET = "companies.get"


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def _row(number: int, name: str, slug: str, **changes: Any) -> dict[str, Any]:
    row = {
        "id": number,
        "name": name,
        "slug": slug,
        "former_names": [],
        "small_logo_thumb_url": "/company/thumb/missing.png",
        "website": f"https://{slug}.example",
        "all_locations": SF,
        "long_description": "",
        "one_liner": "",
        "team_size": 10,
        "industry": "B2B",
        "subindustry": "B2B",
        "launched_at": 1700000000,
        "tags": [],
        "tags_highlighted": [],
        "top_company": False,
        "isHiring": False,
        "nonprofit": False,
        "batch": "Winter 2024",
        "status": "Active",
        "industries": ["B2B"],
        "regions": US,
        "stage": "Early",
        "partners": "Unspecified",
        "app_video_public": False,
        "demo_day_video_public": False,
        "app_answers": None,
        "question_answers": False,
        "url": f"https://www.ycombinator.com/companies/{slug}",
        "api": f"https://yc-oss.github.io/api/batches/winter-2024/{slug}.json",
    }
    return row | changes


def _rows() -> list[dict[str, Any]]:
    payroll: dict[str, Any] = {"tags": ["Payroll", "Fintech"], "industries": ["Fintech"]}
    return [
        _row(
            1,
            "Payloom",
            "payloom",
            website="http://payloom.example/?utm=yc",
            former_names=["ZenWages", "Inc."],
            small_logo_thumb_url="https://bookface-images.s3.amazonaws.com/a.png",
            one_liner="Payroll for small teams",
            long_description="Payloom Inc runs payroll. Syncs with Zorbforce and Zorbforce Lite.",
            team_size=700,
            industry="Fintech",
            subindustry="Fintech -> Payments",
            industries=["Fintech", "Payments"],
            tags=["Payroll", "Fintech"],
            tags_highlighted=["Fintech"],
            top_company=True,
            isHiring=True,
            batch="Summer 2021",
            stage="Growth",
            partners="Robin",
            app_answers=True,
            all_locations="San Francisco, CA, USA; Austin, TX, USA; Remote",
            regions=[*US, "Remote", "Partly Remote"],
        ),
        _row(2, "Quill (fka OpenPen)", "openpen", website="https://quill.example", **payroll),
        _row(3, "Tempo", "tempo", status="Acquired", website=None, team_size=None),
        _row(4, "Tempo", "tempo-2", team_size=40, batch="Winter 2015"),
        _row(5, "Tempo Atomics, Inc.", "tempo-atomics", team_size=0),
        _row(
            6,
            "Let's Do Lunch",
            "lets-do-lunch",
            all_locations="Tbilisi, Tbilisi, Georgia",
            regions=["Georgia", "Remote", "Fully Remote"],
            tags=["E-commerce"],
        ),
        _row(
            7,
            "Peach & Pine",
            "peach-pine",
            all_locations="Atlanta, GA, USA",
            status="Inactive",
            tags=["E-Commerce", "Real Estate"],
            one_liner="Gives Zorbforce a peach",
        ),
        _row(
            8,
            "Côte",
            "cote",
            all_locations="Paris, Île-de-France, France",
            regions=["France", "Europe"],
            website="https://www.producthunt.com/posts/cote",
            batch="Unspecified",
            nonprofit=True,
        ),
        _row(9, "Boomer", "boomer", website="https://boomerjets.example", team_size=-1),
        _row(
            10,
            "Lagos Pay",
            "lagos-pay",
            all_locations="Lagos, LA, Nigeria; LA, Nigeria",
            regions=["Nigeria", "Africa"],
            status="Public",
            team_size=300,
            website="http://",
            **payroll,
        ),
    ]


class Site:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = _rows() if rows is None else rows
        self.meta: Any = {
            "last_updated": "2026-12-24T04:12:16.941Z",
            "companies": {"all": {"count": len(self.rows)}},
        }
        self.body: bytes | None = None
        self.status = 200
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status)
        if request.url.path == f"{BASE}meta.json":
            return httpx.Response(200, json=self.meta)
        assert request.url.path == f"{BASE}companies/all.json"
        body = json.dumps(self.rows).encode() if self.body is None else self.body
        return httpx.Response(200, content=body)


async def _ask(site: Site, settings: Settings, capability: str = SEARCH, **options: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


async def _slugs(settings: Settings, **options: Any) -> list[str]:
    result = await _ask(Site(), settings, **options)
    return [row["slug"] for row in result.data["companies"]]


async def test_full_row_primitive_and_request(settings: Settings) -> None:
    site = Site()
    result = await _ask(site, settings, query="Payloom")
    assert {str(r.url) for r in site.requests} == {
        "https://raw.githubusercontent.com/yc-oss/api/main/companies/all.json",
        "https://raw.githubusercontent.com/yc-oss/api/main/meta.json",
    }
    data = result.data
    assert (data["count"], data["total"]) == (1, 1)
    assert data["companies"][0] == {
        "name": "Payloom",
        "slug": "payloom",
        "yc_id": 1,
        "former_names": ["ZenWages", "Inc."],
        "status": "Active",
        "batch": "Summer 2021",
        "stage": "Growth",
        "team_size": 700,
        "is_hiring": True,
        "top_company": True,
        "nonprofit": False,
        "website": "http://payloom.example/?utm=yc",
        "domain": "payloom.example",
        "one_liner": "Payroll for small teams",
        "description": "Payloom Inc runs payroll. Syncs with Zorbforce and Zorbforce Lite.",
        "industry": "Fintech",
        "subindustry": "Fintech -> Payments",
        "industries": ["Fintech", "Payments"],
        "tags": ["Payroll", "Fintech"],
        "highlighted_tags": ["Fintech"],
        "locations": [SF, "Austin, TX, USA", "Remote"],
        "regions": [*US, "Remote", "Partly Remote"],
        "launched_at": "2023-11-14T22:13:20+00:00",
        "yc_partner": "Robin",
        "logo_url": "https://bookface-images.s3.amazonaws.com/a.png",
        "app_video_public": False,
        "demo_day_video_public": False,
        "app_answers": True,
        "question_answers": False,
        "yc_url": "https://www.ycombinator.com/companies/payloom",
        "json_url": "https://yc-oss.github.io/api/batches/winter-2024/payloom.json",
        "matched_on": "name",
    }
    assert data["as_of"].startswith("2026-12-24T04:12:16")
    assert data["companies_by_status"] == {"Active": 1}
    assert "community copy" in data["note"] and "report their own team size" in data["note"]
    assert "first name of a Y Combinator partner" in data["note"]
    assert "may hold a person's name or email" in data["note"]
    item = result.primitives[0]
    assert (item.kind, item.id) == ("organization", "yc-companies:company:1")
    assert item.identifiers == {"yc_slug": "payloom", "yc_id": "1", "domain": "payloom.example"}
    assert item.url == "https://www.ycombinator.com/companies/payloom"
    assert item.headquarters is None


async def test_blanks_stay_null_and_shared_sites_give_no_domain(settings: Settings) -> None:
    result = await _ask(Site(), settings, sort="name")
    rows = {row["slug"]: row for row in result.data["companies"]}
    assert rows["tempo"]["website"] is None and rows["tempo"]["team_size"] is None
    assert rows["tempo-atomics"]["team_size"] == 0
    assert rows["lagos-pay"]["website"] is None and rows["lagos-pay"]["domain"] is None
    assert rows["cote"]["website"] == "https://www.producthunt.com/posts/cote"
    assert rows["cote"]["domain"] is None and rows["cote"]["batch"] is None
    assert rows["tempo"]["logo_url"] is None and rows["tempo"]["yc_partner"] is None
    assert rows["boomer"]["team_size"] is None
    assert "-1" in rows["boomer"]["team_size_label"]
    assert len({item.id for item in result.primitives}) == 10


@pytest.mark.parametrize(
    ("query", "slug", "matched"),
    [
        ("Payloom, Inc.", "payloom", "name"),
        ("The Payloom Company", "payloom", "name"),
        ("Pay Loom", "payloom", "name"),
        ("payloom's", "payloom", "name"),
        ("is Payloom a YC company", "payloom", "name"),
        ("how many employees does Payloom have", "payloom", "name"),
        ("Payloom Austin TX", "payloom", "name"),
        ("ZenWages", "payloom", "other_name"),
        ("OpenPen", "openpen", "other_name"),
        ("Quill", "openpen", "name"),
        ("Quill (fka OpenPen)", "openpen", "name"),
        ("Boomer Jets", "boomer", "other_name"),
        ("Lets Do Lunch", "lets-do-lunch", "name"),
        ("Let\u2019s Do Lunch", "lets-do-lunch", "name"),
        ("Peach and Pine", "peach-pine", "name"),
        ("Cote", "cote", "name"),
        ("payloom.example", "payloom", "website"),
        ("https://www.payloom.example/pricing?x=1", "payloom", "website"),
        ("sam@payloom.example", "payloom", "website"),
        ("blog.payloom.example", "payloom", "website"),
        ("https://www.ycombinator.com/companies/tempo-2", "tempo-2", "website"),
        ("What does Payloom do?", "payloom", "name"),
        ("What batch was Payloom in?", "payloom", "name"),
        ("Is Payloom public?", "payloom", "name"),
        ("Where is Payloom based?", "payloom", "name"),
        ("What is the website of Payloom?", "payloom", "name"),
        ("Tell me about Payloom", "payloom", "name"),
        ("Payloom team size", "payloom", "name"),
        ("Is Peach & Pine still active?", "peach-pine", "name"),
        ("What was Quill formerly called?", "openpen", "name"),
        ("What does ZenWages do", "payloom", "other_name"),
        ("Is Payloom hiring in Austin?", "payloom", "name"),
    ],
)
async def test_names_and_sites_people_type(
    settings: Settings, query: str, slug: str, matched: str
) -> None:
    rows = (await _ask(Site(), settings, query=query)).data["companies"]
    assert [(row["slug"], row["matched_on"]) for row in rows] == [(slug, matched)]


async def test_same_name_lists_operating_companies_first(settings: Settings) -> None:
    data = (await _ask(Site(), settings, query="Tempo")).data
    assert [r["slug"] for r in data["companies"]] == ["tempo-2", "tempo", "tempo-atomics"]
    assert [r["matched_on"] for r in data["companies"]] == ["name", "name", "part_of_name"]
    assert data["companies_by_status"] == {"Active": 2, "Acquired": 1}
    assert "2 companies share this name" in data["note"]
    assert "Acquired means another company bought it" in data["note"]


async def test_a_company_that_is_not_listed_gives_no_rows(settings: Settings) -> None:
    data = (await _ask(Site(), settings, query="Zorbforce")).data
    assert data["companies"] == [] and data["total"] == 0
    assert "Other profiles that mention zorbforce: 2" in data["note"]
    listed = await _slugs(settings, query="Zorbforce", match="description")
    assert listed == ["peach-pine", "payloom"]
    data = (await _ask(Site(), settings, query="Payloom Global Holdings")).data
    assert data["total"] == 0 and "Payloom (payloom.example)" in data["note"]
    data = (await _ask(Site(), settings, query="Payloom Automation")).data
    assert data["total"] == 0 and "Payloom (payloom.example)" in data["note"]
    data = (await _ask(Site(), settings, query="openpen.example")).data
    assert data["total"] == 0 and "Quill (fka OpenPen) (quill.example)" in data["note"]
    data = (await _ask(Site(), settings, query="https://linkedin.com/company/tempo")).data
    assert data["total"] == 0 and "shared by many companies" in data["note"]
    assert "no letters" in (await _ask(Site(), settings, query="!!!")).data["note"]


async def test_name_only_match(settings: Settings) -> None:
    assert await _slugs(settings, query="payroll", match="name") == []
    assert await _slugs(settings, query="Tempo Atomics", match="name") == ["tempo-atomics"]


async def test_topic_ranks_operating_and_top_companies_first(settings: Settings) -> None:
    data = (await _ask(Site(), settings, query="payroll startups")).data
    assert [r["slug"] for r in data["companies"]] == ["payloom", "lagos-pay", "openpen"]
    assert {r["matched_on"] for r in data["companies"]} == {"tag_or_industry"}


@pytest.mark.parametrize(
    ("query", "read", "slugs"),
    [
        ("fintech in Texas", {"state": "TX"}, ["payloom"]),
        ("fintech Austin, TX", {"city": "austin", "state": "TX"}, ["payloom"]),
        ("startups in Georgia", {"state": "GA"}, ["peach-pine"]),
        ("companies in Nigeria", {"country": "nigeria"}, ["lagos-pay"]),
        ("companies in Europe", {"country": "europe"}, ["cote"]),
        ("payroll companies hiring", {"hiring": True}, ["payloom"]),
        ("hiring payroll startups", {"hiring": True}, ["payloom"]),
        ("YC S21 payroll", {"batch": "Summer 2021"}, ["payloom"]),
        ("Winter 2015", {"batch": "Winter 2015"}, ["tempo-2"]),
        ("yc 2015", {"batch": "2015"}, ["tempo-2"]),
        ("acquired startups", {"status": "acquired"}, ["tempo"]),
        ("public companies", {"status": "public"}, ["lagos-pay"]),
        ("top YC companies", {"top_company": True}, ["payloom"]),
        ("remote companies", {"remote": "fully"}, ["lets-do-lunch"]),
        ("over 300 employees", {"min_team_size": 301}, ["payloom"]),
        ("at least 300 employees", {"min_team_size": 300}, ["payloom", "lagos-pay"]),
        (
            "startups under 40 employees",
            {"max_team_size": 39},
            ["cote", "lets-do-lunch", "openpen", "peach-pine"],
        ),
        ("no more than 9 employees", {"max_team_size": 9}, []),
        ("startups with 40 employees", {"min_team_size": 40, "max_team_size": 40}, ["tempo-2"]),
        ("40 person startups", {"min_team_size": 40, "max_team_size": 40}, ["tempo-2"]),
        ("fintech companies not hiring", {"hiring": False}, ["lagos-pay", "openpen"]),
        ("companies no longer active", {"status": "inactive"}, ["peach-pine"]),
        ("fully remote startups", {"remote": "fully"}, ["lets-do-lunch"]),
        ("partly remote startups", {"remote": "partly"}, ["payloom"]),
        ("Nigerian startups", {"country": "nigeria"}, ["lagos-pay"]),
        ("French companies", {"country": "france"}, ["cote"]),
        ("African fintech", {"country": "africa"}, ["lagos-pay"]),
        ("startups in Austin tx", {"city": "austin", "state": "TX"}, ["payloom"]),
        ("startups in LA, Nigeria", {"city": "la, nigeria"}, ["lagos-pay"]),
        (
            "startups in Paris, Île-de-France, France",
            {"city": "paris, ile de france, france"},
            ["cote"],
        ),
        ("startups in Tbilisi, Georgia", {"city": "tbilisi, georgia"}, ["lets-do-lunch"]),
        ("largest fintech companies", {"sort": "largest"}, ["payloom", "lagos-pay", "openpen"]),
        ("smallest fintech companies", {"sort": "smallest"}, ["openpen", "lagos-pay", "payloom"]),
        (
            "companies with 40 to 300 employees",
            {"min_team_size": 40, "max_team_size": 300},
            ["lagos-pay", "tempo-2"],
        ),
    ],
)
async def test_filters_written_in_the_query(
    settings: Settings, query: str, read: dict[str, Any], slugs: list[str]
) -> None:
    data = (await _ask(Site(), settings, query=query)).data
    assert data["filters_read_from_query"] == read
    assert [row["slug"] for row in data["companies"]] == slugs


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("fintech Bay Area", "cities, not areas"),
        ("Series A fintech", "no funding rounds"),
        ("founders of Payloom", "does not name founders"),
        ("startups hiring engineers", "not for which jobs"),
        ("payroll startups outside the US", "No filter leaves out a place"),
    ],
)
async def test_questions_the_directory_cannot_answer(
    settings: Settings, query: str, words: str
) -> None:
    data = (await _ask(Site(), settings, query=query)).data
    assert data["total"] == 0 and words in data["note"]


async def test_a_company_name_that_starts_with_a_place(settings: Settings) -> None:
    rows = [*_rows(), _row(11, "Dallas Co", "dallas", all_locations="Dallas, TX, USA")]
    rows[-1]["one_liner"] = "Better instruments"
    data = (await _ask(Site(rows), settings, query="Texas Instruments")).data
    assert data["total"] == 0 and data["filters_read_from_query"] == {}


@pytest.mark.parametrize(
    ("options", "slugs"),
    [
        ({"industry": "fintech"}, ["payloom", "lagos-pay", "openpen"]),
        ({"industry": "Payments"}, ["payloom"]),
        ({"tags": ["e commerce"]}, ["lets-do-lunch", "peach-pine"]),
        ({"tags": ["Ecommerce", "real estate"]}, ["peach-pine"]),
        ({"batch": "w15"}, ["tempo-2"]),
        ({"batch": "2021"}, ["payloom"]),
        ({"status": "acquired"}, ["tempo"]),
        ({"stage": "growth"}, ["payloom"]),
        ({"min_team_size": 300}, ["payloom", "lagos-pay"]),
        ({"max_team_size": 40, "batch": "Winter 2015"}, ["tempo-2"]),
        ({"hiring": True}, ["payloom"]),
        ({"nonprofit": True}, ["cote"]),
        ({"top_company": True}, ["payloom"]),
        ({"remote": "partly"}, ["payloom"]),
        ({"city": "Austin, Texas"}, ["payloom"]),
        ({"city": "Paris"}, ["cote"]),
        ({"city": "Paris, Île-de-France, France"}, ["cote"]),
        ({"city": "Paris, Somewhere, France"}, ["cote"]),
        ({"city": "Paris, Texas"}, []),
        ({"city": "Paris, Europe"}, ["cote"]),
        ({"city": "Tbilisi, Georgia"}, ["lets-do-lunch"]),
        ({"city": "LA, Nigeria"}, ["lagos-pay"]),
        ({"city": ", ,"}, []),
        ({"state": "georgia"}, ["peach-pine"]),
        ({"country": "Georgia"}, ["lets-do-lunch"]),
        ({"state": "LA"}, []),
        ({"country": "Europe", "city": "Paris"}, ["cote"]),
        ({"city": "Paris", "country": "Nigeria"}, []),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], slugs: list[str]) -> None:
    assert await _slugs(settings, **options) == slugs


async def test_city_and_state_must_be_the_same_office(settings: Settings) -> None:
    assert await _slugs(settings, city="San Francisco", state="TX") == []


async def test_accents_and_country_belong_to_one_office(settings: Settings) -> None:
    two = _row(
        11,
        "Twin",
        "twin",
        all_locations="Cambridge, MA, USA; London, England, United Kingdom",
        regions=[*US, "United Kingdom", "Europe"],
    )
    sao = _row(12, "Sol", "sol", all_locations="São Paulo, SP, Brazil", regions=["Brazil"])
    site = Site([*_rows(), two, sao])
    assert (await _ask(site, settings, city="Cambridge", country="UK")).data["total"] == 0
    assert (await _ask(site, settings, city="Cambridge, MA")).data["total"] == 1
    assert (await _ask(site, settings, city="London", country="UK")).data["total"] == 1
    assert (await _ask(site, settings, city="Sao Paulo")).data["total"] == 1


async def test_topic_order_and_a_company_named_after_a_topic(settings: Settings) -> None:
    site = Site(
        [
            *_rows(),
            _row(11, "Payroll", "payroll", one_liner="Payroll technologies", tags=["Payroll"]),
            _row(12, "Easy Payroll", "easy", team_size=900),
            _row(13, "Old", "old", status="Acquired", team_size=5000, tags=["Payroll"]),
        ]
    )
    rows = (await _ask(site, settings, query="payroll")).data["companies"]
    assert [r["slug"] for r in rows] == [
        "payroll",
        "payloom",
        "lagos-pay",
        "openpen",
        "old",
        "easy",
    ]
    assert rows[0]["matched_on"] == "name" and rows[-1]["matched_on"] == "part_of_name"
    rows = (await _ask(site, settings, query="payroll technologies")).data["companies"]
    assert [r["slug"] for r in rows] == ["payroll"]


async def test_blank_sizes_are_left_out_and_counted(settings: Settings) -> None:
    data = (await _ask(Site(), settings, max_team_size=9)).data
    assert data["total"] == 0
    assert "3 more fit but give no team size or a size of 0" in data["note"]


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"industry": "Fintch"}, "Close ones are Fintech"),
        ({"industry": "Payroll"}, "Payroll is a tag"),
        ({"tags": ["Basketry"]}, "no tag Basketry"),
        ({"country": "Cuba"}, "country or region Cuba"),
        ({"city": "Pariss"}, "Close ones are Paris"),
        ({"batch": "Fall 2019"}, "No company is listed for batch Fall 2019"),
        ({"query": "Payloom", "hiring": False}, "does list Payloom (payloom.example)"),
        ({"city": "Paris, Somewhere"}, "No office line has Somewhere."),
        ({"city": "Paris, Texas"}, "No office fits the city, state and country together"),
        ({"query": "X86 edi"}, "all of these words: x86 edi"),
        ({"query": "Any"}, "No company is listed as exactly any"),
        ({"query": "payroll", "state": "GA"}, "Without the location filter 3 would fit"),
        ({"query": "qwertyuiop"}, "No company name or profile has all of these words"),
    ],
)
async def test_no_match_says_why(settings: Settings, options: dict[str, Any], words: str) -> None:
    data = (await _ask(Site(), settings, **options)).data
    assert (data["companies"], data["count"], data["total"]) == ([], 0, 0)
    assert words in data["note"]


async def test_provinces_codes_and_names(settings: Settings) -> None:
    canada = {"regions": ["Canada", "America / Canada"]}
    site = Site(
        [
            *_rows(),
            _row(11, "Maple", "maple", all_locations="Toronto, ON, Canada", **canada),
            _row(12, "Birch", "birch", all_locations="Ottawa, ON, Canada", **canada),
            _row(13, "Fir", "fir", all_locations="Vancouver, BC, Canada", **canada),
            _row(14, "Citrus", "citrus", all_locations="Ontario, CA, USA"),
            _row(15, "Bagel", "bagel", all_locations="New York, NY, USA"),
            _row(16, "Pretzel", "pretzel", all_locations="New York City, NY, USA"),
        ]
    )

    async def listed(**options: Any) -> list[str]:
        rows = (await _ask(site, settings, **options)).data["companies"]
        return sorted(row["slug"] for row in rows)

    for city in ("Toronto, ON, Canada", "Toronto, ON", "Toronto, Ontario", "Toronto, Canada"):
        assert await listed(city=city) == ["maple"], city
        assert await listed(query=f"startups in {city}") == ["maple"], city
    assert await listed(query="vancouver bc startups") == ["fir"]
    assert await listed(query="startups in Ontario") == ["birch", "maple"]
    assert await listed(country="Ontario") == ["birch", "maple"]
    assert await listed(query="startups in Ontario, CA") == ["citrus"]
    assert await listed(city="Vancouver, Ontario") == []
    assert await listed(city="New York") == ["bagel", "pretzel"]


async def test_an_address_is_matched_as_a_site_before_a_name(settings: Settings) -> None:
    site = Site(
        [
            *_rows(),
            _row(11, "Mono", "mono-2", website="https://mono.example", team_size=900),
            _row(12, "Mono", "mono", website="https://mono.co"),
            _row(13, "Reel.tv", "reel", website="https://reels.example", former_names=["Film.co"]),
            _row(14, "Leaf", "leaf", website="https://app.leaf.example"),
            _row(15, "Fern", "fern", website="https://fern.co.uk"),
        ]
    )
    rows = (await _ask(site, settings, query="mono.co")).data["companies"]
    assert [(r["slug"], r["matched_on"]) for r in rows] == [("mono", "website")]
    data = (await _ask(site, settings, query="tempo.co")).data
    assert data["total"] == 0 and "No company in the directory lists tempo.co" in data["note"]
    for query in ("Reel.tv", "Film.co"):
        rows = (await _ask(site, settings, query=query)).data["companies"]
        assert [r["slug"] for r in rows] == ["reel"], query
    for domain, total in (
        ("leaf.example", 1),
        ("fern.co.uk", 1),
        ("co.uk", 0),
        ("notpayloom.example", 0),
    ):
        assert (await _ask(site, settings, GET, domain=domain)).data["total"] == total, domain


async def test_the_typed_spelling_and_real_former_names_rank_first(settings: Settings) -> None:
    site = Site(
        [
            *_rows(),
            _row(11, "Flexa", "flexa", former_names=["Sway", "Swarm Fleet"]),
            _row(12, "The Flexa Company", "the-flexa-company", team_size=900),
            _row(13, "Hive", "hive", tags=["Swarm Fleet"], team_size=900),
        ]
    )
    data = (await _ask(site, settings, query="Flexa")).data
    assert [r["slug"] for r in data["companies"]] == ["flexa", "the-flexa-company"]
    data = (await _ask(site, settings, query="The Flexa Company")).data
    assert data["companies"][0]["slug"] == "the-flexa-company"
    data = (await _ask(site, settings, query="Swarm Fleet")).data
    assert [(r["slug"], r["matched_on"]) for r in data["companies"]] == [
        ("flexa", "other_name"),
        ("hive", "tag_or_industry"),
    ]
    assert "A row marked other_name had that name before" in data["note"]
    data = (await _ask(site, settings, query="Tempo")).data
    assert "2 companies share this name" in data["note"] and "other_name" not in data["note"]


async def test_a_name_inside_a_question_needs_the_right_place(settings: Settings) -> None:
    site = Site(
        [
            *_rows(),
            _row(11, "Page", "page"),
            _row(12, "Austin", "austin", all_locations="Portland, OR, USA"),
            _row(13, "Clip", "clip", former_names=["Payroll"], team_size=9000),
            _row(14, "Loud", "loud", one_liner="Not fintech", team_size=9000),
        ]
    )

    async def listed(query: str) -> list[str]:
        return [r["slug"] for r in (await _ask(site, settings, query=query)).data["companies"]]

    assert await listed("What is Page?") == ["page"]
    assert await listed("status page") == []
    assert await listed("who is in Austin") == ["payloom"]
    assert await listed("Tempo companies acquired") == ["tempo"]
    data = (await _ask(site, settings, query="startups in Portland or Seattle")).data
    assert "state" not in data["filters_read_from_query"]
    assert (await listed("payroll"))[0] == "payloom"
    assert (await listed("largest fintech companies"))[0] == "payloom"
    assert "loud" in await listed("fintech companies")


async def test_a_name_and_a_former_name_are_not_the_same_name(settings: Settings) -> None:
    rows = [*_rows(), _row(11, "Bolt", "bolt"), _row(12, "Nut", "nut", former_names=["Bolt"])]
    data = (await _ask(Site(rows), settings, query="Bolt")).data
    assert [r["matched_on"] for r in data["companies"]] == ["name", "other_name"]
    assert "share this name" not in data["note"]


async def test_mentions_count_words_side_by_side(settings: Settings) -> None:
    site = Site(
        [
            *_rows(),
            _row(11, "Rung AI", "rung-ai", one_liner="Labels"),
            _row(12, "Apart", "apart", one_liner="AI for every rung", team_size=900),
            _row(13, "Together", "together", long_description="From Meta and Rung AI."),
        ]
    )
    data = (await _ask(site, settings, query="Rung AI")).data
    assert data["total"] == 1 and "Other profiles that mention rung ai: 1." in data["note"]
    data = (await _ask(site, settings, query="Rung AI", match="description")).data
    assert [r["slug"] for r in data["companies"]] == ["rung-ai", "together", "apart"]
    assert "2 profiles have the words rung ai side by side" in data["note"]


async def test_a_status_that_cannot_be_left_out(settings: Settings) -> None:
    data = (await _ask(Site(), settings, query="fintech not acquired")).data
    assert data["total"] == 3 and data["filters_read_from_query"] == {}
    assert "The words not acquired were not used." in data["note"]


async def test_status_notes_and_counts_cover_all_matches(settings: Settings) -> None:
    result = await _ask(Site(), settings, query="Tempo", limit=1)
    assert result.data["companies_by_status"] == {"Active": 2, "Acquired": 1}
    data = (await _ask(Site(), settings, status="inactive")).data
    assert "Inactive means" in data["note"]
    data = (await _ask(Site(), settings, query="Tempo", status="acquired")).data
    assert data["total"] == 1 and "2 more fit but have another status" in data["note"]


async def test_a_legal_ending_asks_for_a_company(settings: Settings) -> None:
    data = (await _ask(Site(), settings, query="Payroll Syncs Inc")).data
    assert data["total"] == 0 and "exactly payroll syncs inc." in data["note"]


async def test_industry_covers_labels_that_start_with_the_word(settings: Settings) -> None:
    rows = [
        *_rows(),
        _row(11, "Ward", "ward", industries=["Healthcare"]),
        _row(12, "Yoga", "yoga", industries=["Consumer Health and Wellness"]),
    ]
    data = (await _ask(Site(rows), settings, industry="health")).data
    assert data["total"] == 2
    assert "health covers Consumer Health and Wellness, Healthcare." in data["note"]
    data = (await _ask(Site(rows), settings, industry="wellness")).data
    assert "wellness covers Consumer Health and Wellness." in data["note"]
    assert "covers" not in (await _ask(Site(rows), settings, industry="healthcare")).data["note"]


async def test_batches_of_one_year(settings: Settings) -> None:
    rows = [
        _row(20 + i, f"Batch {i}", f"b{i}", batch=f"{season} 2024", team_size=i + 1)
        for i, season in enumerate(("Winter", "Spring", "Summer", "Fall"))
    ]
    site = Site(rows)
    for code, slug in (("X24", "b1"), ("F24", "b3")):
        for options in ({"batch": code}, {"query": f"YC {code}"}):
            found = (await _ask(site, settings, **options)).data["companies"]
            assert [r["slug"] for r in found] == [slug]
    for options in ({"sort": "newest_batch"}, {"query": "newest YC companies"}):
        found = (await _ask(site, settings, **options)).data["companies"]
        assert [r["slug"] for r in found] == ["b3", "b2", "b1", "b0"]
    with pytest.raises(InvalidOptions, match="Keep one of them"):
        await _ask(site, settings, query="newest YC companies", sort="largest")


async def test_query_and_option_that_disagree(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Keep one of them"):
        await _ask(Site(), settings, query="fintech in Texas", state="CA")
    found = await _slugs(settings, query="payroll in Austin", city="Austin, TX")
    assert found == ["payloom"]


async def test_paging_reaches_every_company_once(settings: Settings) -> None:
    seen: list[str] = []
    offset = 0
    while True:
        result = await _ask(Site(), settings, limit=3, offset=offset)
        assert result.page.total == result.data["total"] == 10
        seen += [row["slug"] for row in result.data["companies"]]
        if result.page.next_cursor is None:
            break
        offset = int(result.page.next_cursor)
    assert len(seen) == len(set(seen)) == 10
    exact = await _ask(Site(), settings, limit=5, offset=5)
    assert exact.page.next_cursor is None and exact.data["count"] == 5
    past = await _ask(Site(), settings, offset=50)
    assert past.data["count"] == 0 and past.page.next_cursor is None
    assert "offset is past the last of 10" in past.data["note"]


async def test_sorts(settings: Settings) -> None:
    assert (await _slugs(settings, sort="largest"))[:3] == ["payloom", "lagos-pay", "tempo-2"]
    smallest = await _slugs(settings, sort="smallest")
    assert smallest[-1] == "tempo-atomics" and smallest[6] == "payloom"
    assert (await _slugs(settings, sort="name"))[0] == "boomer"
    newest = await _slugs(settings, sort="newest_batch")
    assert newest[-3:] == ["payloom", "tempo-2", "cote"]


@pytest.mark.parametrize(
    ("options", "slug"),
    [
        ({"slug": "Tempo-2"}, "tempo-2"),
        ({"slug": "https://www.ycombinator.com/companies/tempo-2/"}, "tempo-2"),
        ({"domain": "https://www.payloom.example/about"}, "payloom"),
    ],
)
async def test_get(settings: Settings, options: dict[str, Any], slug: str) -> None:
    result = await _ask(Site(), settings, GET, **options)
    assert [row["slug"] for row in result.data["companies"]] == [slug]
    assert result.data["count"] == result.data["total"] == len(result.primitives) == 1


async def test_get_without_a_match(settings: Settings) -> None:
    data = (await _ask(Site(), settings, GET, slug="quill")).data
    assert data["companies"] == [] and "Quill (fka OpenPen) (quill.example)" in data["note"]
    data = (await _ask(Site(), settings, GET, domain="nobody.example")).data
    assert data["companies"] == [] and "may not be a Y Combinator company" in data["note"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"q": "x"}),
        (SEARCH, {"query": ""}),
        (SEARCH, {"limit": 0}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"offset": -1}),
        (SEARCH, {"batch": "next one"}),
        (SEARCH, {"state": "Ontario"}),
        (SEARCH, {"status": "dead"}),
        (SEARCH, {"tags": [""]}),
        (SEARCH, {"min_team_size": 9, "max_team_size": 3}),
        (GET, {}),
        (GET, {"slug": "a", "domain": "b.example"}),
        (GET, {"slug": "Two Words"}),
        (GET, {"domain": "word"}),
    ],
)
async def test_invalid_options(
    settings: Settings, capability: str, options: dict[str, Any]
) -> None:
    site = Site()
    with pytest.raises(ValidationError):
        await _ask(site, settings, capability, **options)
    assert site.requests == []


async def test_missing_column_is_named(settings: Settings) -> None:
    rows = _rows()
    for row in rows:
        del row["isHiring"], row["team_size"]
    with pytest.raises(UpstreamError, match="team_size, isHiring"):
        await _ask(Site(rows), settings)


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"isHiring": "true"}, "no usable is_hiring"),
        ({"status": None}, "no usable status"),
        ({"batch": 24}, "no usable batch"),
        ({"team_size": "10"}, "no usable team_size"),
        ({"id": 7}, "lists a company twice"),
    ],
)
async def test_values_of_the_wrong_type_are_an_error(
    settings: Settings, changes: dict[str, Any], words: str
) -> None:
    with pytest.raises(UpstreamError, match=words):
        await _ask(Site([row | changes for row in _rows()]), settings)


async def test_a_launch_date_out_of_range_is_null(settings: Settings) -> None:
    rows = [row | {"launched_at": 10**15} for row in _rows()]
    data = (await _ask(Site(rows), settings, query="Payloom")).data
    assert data["companies"][0]["launched_at"] is None


async def test_a_partial_or_broken_file_is_an_error(settings: Settings) -> None:
    site = Site()
    site.body = json.dumps(site.rows).encode()[:-40]
    with pytest.raises(UpstreamError, match="cut off"):
        await _ask(site, settings)
    site = Site()
    site.rows = site.rows[:-1]
    with pytest.raises(UpstreamError, match="promises 10 companies and .* has 9"):
        await _ask(site, settings)
    site = Site()
    site.meta = {"companies": {}}
    with pytest.raises(UpstreamError, match="last_updated"):
        await _ask(site, settings)
    with pytest.raises(UpstreamError, match="not a list"):
        await _ask(Site([]), settings)
    with pytest.raises(UpstreamError, match="no name, slug or id"):
        await _ask(Site([*_rows(), _row(12, "", "blank")]), settings)
    site = Site()
    site.status = 500
    with pytest.raises(UpstreamError):
        await _ask(site, settings)


async def test_the_file_is_read_once(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site()
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    await call_adapter(adapter, SEARCH, {"query": "Tempo"})
    await call_adapter(adapter, GET, {"slug": "tempo"})
    assert len(site.requests) == 2
    later = SimpleNamespace(monotonic=lambda: time.monotonic() + 86_400)
    monkeypatch.setattr("pergamon.providers.bulk_files.time", later)
    await call_adapter(adapter, GET, {"slug": "tempo"})
    await http.close()
    assert len(site.requests) == 4


def test_descriptor_states_the_license(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    assert "No license is stated" in str(adapter.descriptor.license)
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}


@pytest.mark.parametrize(
    ("column", "value"),
    [("tags", "Payroll"), ("all_locations", [SF]), ("website", {"url": "https://a.example"})],
)
async def test_a_column_in_a_new_shape_is_not_an_empty_one(
    settings: Settings, column: str, value: Any
) -> None:
    with pytest.raises(UpstreamError, match=f"no usable {column}"):
        await _ask(Site([row | {column: value} for row in _rows()]), settings)


async def test_companies_without_tags_are_still_read(settings: Settings) -> None:
    result = await _ask(Site([row | {"tags": []} for row in _rows()]), settings, query="Tempo")
    assert result.data["companies"][0]["tags"] == []
