"""Broken pages, pages that were left and lists. Every company and page here is made up."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from test_company_sites import _FILLER, CLAIMS, ask, link, page

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.providers import company_sites


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


async def read(settings: Settings, site: Any, *topics: str, **more: Any) -> dict[str, Any]:
    if topics:
        more["topics"] = [*topics]
    data, _ = await ask(settings, site, CLAIMS, **more)
    return data


def rows(data: dict[str, Any], *keys: str) -> list[tuple[Any, ...]]:
    return [tuple(row[key] for key in keys or ("status", "low")) for row in data["claims"]]


# --- broken but common HTML

_TRUCKS = "<p>We run 45 trucks.</p>"


@pytest.mark.parametrize(
    "html",
    [
        f"<html><head><title>Acme</title><body>{_TRUCKS}{_FILLER}</body></html>",
        f"<head><title>Acme</title><style>p {{color: red}}</style>{_TRUCKS}{_FILLER}",
        f"<title>Acme</title>{_TRUCKS}{_FILLER}",
        f"<body><label>Pick a shop<main>{_TRUCKS}{_FILLER}</main></body>",
        f"<body><button>Menu<nav><a href='/a'>A</a></nav><main>{_TRUCKS}{_FILLER}</main></body>",
        f"<body><blockquote>Hello<main><h1>Acme</h1>{_TRUCKS}{_FILLER}</main></body>",
        f"<body><div><p><b>{_TRUCKS}<table><tr><td>{_FILLER}</div></body>",
        f"<body><article class='post tag-tire-review category-quotes'>{_TRUCKS}{_FILLER}</article>",
        f"<body><form class='quote-form'></form><div class='quote'><form></form>{_TRUCKS}{_FILLER}",
    ],
)
async def test_broken_html_keeps_its_text(settings: Settings, html: str) -> None:
    data = await read(settings, html, "trucks")
    assert rows(data) == [("stated", 45)]


async def test_words_of_a_customer_beside_a_quotation_mark(settings: Settings) -> None:
    body = "<p class='quote'>We run 45 trucks and they wash them all.</p>"
    data = await read(settings, page(body), "trucks")
    assert not [row for row in data["claims"] if row["status"] == "stated"]


async def test_a_page_drawn_by_scripts_still_has_its_description(settings: Settings) -> None:
    html = (
        "<head><title>Acme</title><meta name='description' content='Acme runs 45 trucks.'></head>"
        "<body><div id='root'></div><script src='/app.js'></script></body>"
    )
    data = await read(settings, html, "trucks")
    assert rows(data, "status", "low", "found_in") == [("stated", 45, "page description")]


@pytest.mark.parametrize(
    "html",
    [
        "<html><head><script>window.onload=function(){window.location.href='/lander'}</script>"
        "</head></html>",
        "<html><body><script>window.park = 'x'</script></body></html>",
        "<html><body>This domain has been recently registered with Namesmith.</body></html>",
        "<html><body><script src='https://img.sedoparking.com/x.js'></script></body></html>",
    ],
)
async def test_a_parked_domain_is_called_parked(settings: Settings, html: str) -> None:
    data, web = await ask(settings, html)
    assert (data["status"], data["reason"]) == ("parked", "parked")
    assert web.asked == ["acme.example/"]


async def test_a_script_that_moves_the_visitor_is_followed(settings: Settings) -> None:
    move = "<html><head><script>window.location = '/home.html';</script></head></html>"
    data = await read(settings, {"/": move, "/home.html": page(_TRUCKS)}, "trucks")
    assert rows(data) == [("stated", 45)]


async def test_a_check_for_robots_is_no_script_page(settings: Settings) -> None:
    data, _ = await ask(settings, "<title>Bot Verification</title><script>x()</script>")
    assert data["reason"] == "bot_check"


# --- which pages were read, and the truth about the others


async def test_pages_left_out_are_named(settings: Settings) -> None:
    names = [f"page-{number}" for number in range(8)]
    site = {f"/{name}": page("<p>Hello</p>") for name in names}
    site["/"] = page("", nav="".join(link(f"/{name}") for name in names))
    data, web = await ask(settings, site, CLAIMS, topics=["trucks"], max_pages=4)
    assert len(web.asked) == 4  # the whole budget is used
    assert data["all_relevant_pages_read"] is False
    assert data["other_pages_not_read_total"] == 5
    assert "https://acme.example/page-3" in data["other_pages_not_read"]
    assert any("5 more pages of the site are linked and not read" in n for n in data["notes"])
    small = {"/": page("", nav=link("/team")), "/team": page(_TRUCKS)}
    small["/"] = small["/"].replace("<li><a href='/blog/'>Blog</a></li>", "")
    data = await read(settings, small, "trucks")
    assert (rows(data), data["all_relevant_pages_read"]) == ([("stated", 45)], True)


async def test_the_page_that_fits_goes_first(settings: Settings) -> None:
    nav = "".join(link(f"/{n}") for n in ("news-room", "team", "careers", "private-label"))
    site = {"/": page("", nav=nav), "/private-label": page("<p>Our plant is SQF Level 2.</p>")}
    data, web = await ask(settings, site, CLAIMS, topics=["food_safety"], max_pages=2)
    assert web.asked[1:] == ["acme.example/private-label"]
    assert rows(data, "status", "standard") == [("certified", "SQF")]
    site["/"] = page("", nav=link("/news-room") + link("/careers"))
    site["/careers"] = page("<p>We employ 85 people.</p>")
    data, web = await ask(settings, site, CLAIMS, topics=["employees"], max_pages=2)
    assert web.asked[1:] == ["acme.example/careers"]


async def test_a_page_leads_to_the_next(settings: Settings) -> None:
    site = {
        "/": page("", nav=link("/quality")),
        "/quality": page("<p>Quality matters.</p>", nav=link("/quality/certifications")),
        "/quality/certifications": page("<p>We are SQF certified.</p>"),
    }
    data = await read(settings, site, "food_safety")
    assert rows(data, "status", "standard") == [("certified", "SQF")]


@pytest.mark.parametrize("words", ["SQF", "food safety SQF"])
async def test_words_asked_for_lead_to_the_page_of_their_topic(
    settings: Settings, words: str
) -> None:
    site = {
        "/": page("", nav=link("/news-room") + link("/quality")),
        "/quality": page("<p>All plants are SQF certified.</p>"),
    }
    _, web = await ask(settings, site, CLAIMS, look_for=[words], max_pages=2)
    assert web.asked[1:] == ["acme.example/quality"]


async def test_pages_can_be_asked_for(settings: Settings) -> None:
    site = {"/": page("", nav=link("/about")), "/hidden": page(_TRUCKS)}
    data, web = await ask(settings, site, CLAIMS, topics=["trucks"], pages=["/hidden"], max_pages=2)
    assert web.asked[1:] == ["acme.example/hidden"]
    assert rows(data) == [("stated", 45)]
    for wrong in ("https://globex.example/about", "//globex.example/a", "about us", "/a b"):
        with pytest.raises(ValidationError):
            await ask(settings, site, CLAIMS, topics=["trucks"], pages=[wrong])


@pytest.mark.parametrize(
    ("address", "text"),
    [
        ("https://trust.acme.example/", "Trust Center"),
        ("https://acme.safebase.io/", "Security"),
        ("https://app.drata.com/trust/acme", "Our controls"),
        ("https://reports.globex.example/acme", "Trust Center"),
    ],
)
async def test_a_trust_center_elsewhere_is_named(
    settings: Settings, address: str, text: str
) -> None:
    home = page("<p>We take care of data.</p>", nav=link(address, text))
    site: dict[str, Any] = {"acme.example": {"/": home}}
    if "trust.acme" in address:
        moved = {"location": "https://acme.safebase.io/"}

        site["trust.acme.example"] = {"/": httpx.Response(302, headers=moved)}
    data, _ = await ask(settings, site, CLAIMS, topics=["security_compliance"])
    [row] = [row for row in data["pages_not_read"] if row["reason"] == "trust_center"]
    assert row["url"].startswith(address.rstrip("/"))
    assert data["all_relevant_pages_read"] is False
    assert data["status"] == "partly_read"
    data, _ = await ask(settings, site, CLAIMS, topics=["trucks"])
    assert not [row for row in data["pages_not_read"] if row["reason"] == "trust_center"]


async def test_a_trust_center_on_the_same_site_is_read(settings: Settings) -> None:
    site = {
        "acme.example": {"/": page("", nav=link("https://trust.acme.example/", "Trust"))},
        "trust.acme.example": {"/": page("<p>We are SOC 2 Type II certified.</p>")},
    }
    data = await read(settings, site, "security_compliance")
    assert rows(data, "status", "standard") == [("certified", "SOC 2 Type II")]


async def test_a_move_to_a_larger_organisation_is_said(settings: Settings) -> None:

    away = httpx.Response(301, headers={"location": "https://www.globex.example/brands/acme"})
    data = await read(
        settings,
        {"acme.example": {"/": away}, "www.globex.example": {"/brands/acme": page("")}},
        "trucks",
    )
    assert data["status"] == "moved"
    assert "a new owner or a place in a larger organisation" in data["notes"][0]
    near = httpx.Response(301, headers={"location": "https://www.globexpumps-ohio.example/shop"})
    sites = {
        "globexpumps.example": {"/": near},
        "www.globexpumps-ohio.example": {"/shop": page(_TRUCKS)},
    }
    data = await read(settings, sites, "trucks", host="globexpumps.example")
    assert rows(data) == [("stated", 45)]
    assert any("a branch or a part of a larger organisation" in note for note in data["notes"])


async def test_a_site_without_encryption_is_said(settings: Settings) -> None:

    with pytest.raises(UpstreamError) as error:
        await ask(
            settings, {"/": httpx.Response(301, headers={"location": "http://acme.example/"})}
        )
    assert "only at an http address without encryption" in str(error.value)
    with pytest.raises(UpstreamError) as error:
        await ask(settings, {"acme.example": {"/": httpx.ConnectError("refused")}})
    assert "only https addresses are opened" in str(error.value)


# --- certificates

_CERTIFICATES = [
    ("All plants are SQF Certified.", "food_safety", "certified", "SQF"),
    ("Both of our facilities are BRC certified.", "food_safety", "certified", "BRCGS"),
    ("SQF Level 2", "food_safety", "certified", "SQF"),
    ("We hold an SQF Code Level III rating.", "food_safety", "certified", "SQF"),
    ("Our bakery is BRC AA rated.", "food_safety", "certified", "BRCGS"),
    ("Our SQF facility opened in Dayton.", "food_safety", "stated", "SQF"),
    ("SQF stands for Safe Quality Food.", "food_safety", "mentions", "SQF"),
    (
        "We help growers who want SQF Level 2 to pass a food plant audit in the coming season.",
        "food_safety",
        "mentions",
        "SQF",
    ),
    (
        "Order Without Fuss: our tool gives readiness for audits such as SOC 2 and saves hours.",
        "security_compliance",
        "mentions",
        "SOC 2",
    ),
    ("We are not SOC 2 certified.", "security_compliance", "not_certified", "SOC 2"),
]


@pytest.mark.parametrize(("line", "topic", "status", "standard"), _CERTIFICATES)
async def test_own_words_about_a_certificate(
    settings: Settings, line: str, topic: str, status: str, standard: str
) -> None:
    data = await read(settings, page(f"<p>{line}</p>"), topic)
    assert rows(data, "status", "standard") == [(status, standard)]


@pytest.mark.parametrize(
    ("asked", "line", "found"),
    [
        ("AS9100", "We are AS9100D certified.", True),
        ("AS9100", "Certified to AS 9100 Rev D since 2018.", True),
        ("AS9100", "Certified to AS9100-D.", True),
        ("AS 9100", "Our AS9100 shop", True),
        ("SOC2", "A SOC 2 report is ready.", True),
        ("AS9100", "Part AS91003 is in stock.", False),
        ("ISO 9001", "ISO9001:2015 registered", True),
        ("2 trucks", "We have 24 trucks.", False),
    ],
)
async def test_words_asked_for_match_versions(
    settings: Settings, asked: str, line: str, found: bool
) -> None:
    data = await read(settings, page(f"<p>{line}</p>"), look_for=[asked])
    assert bool(data["sentences"]) is found


# --- whose numbers they are


@pytest.mark.parametrize(
    ("topic", "lines", "expected"),
    [
        (
            "units_managed",
            ["We manage over 40,000 units.", "We now have 12,000 units under management in Ohio."],
            [("stated", 40000), ("part", 12000)],
        ),
        ("units_managed", ["We manage 900 homes in Dayton."], [("stated", 900)]),
        (
            "units_managed",
            ["As a company with over 1,800 units under management, Acme helps."],
            [("stated", 1800)],
        ),
        ("guest_rooms", ["The hotel renovated all 463 guest rooms."], [("stated", 463)]),
        ("units_managed", ["1 Homes"], []),
        (
            "locations",
            ["Each office is independently owned and operated.", "300 offices nationwide"],
            [("brand_total", 300)],
        ),
        (
            "locations",
            [
                "Each shop is independently owned and operated.",
                "Acme has 300 locations nationwide.",
            ],
            [("stated", 300)],
        ),
        (
            "customers_served",
            ["Before joining us he purchased a pool cleaning route of 100 pools."],
            [("past", 100)],
        ),
        ("trucks", ["We offer our own trucks and one load per truck."], [("mentions", 1)]),
        ("aircraft", ["We have the first 4 aircraft reserved."], [("planned", 4)]),
    ],
)
async def test_totals_and_parts(
    settings: Settings, topic: str, lines: list[str], expected: list[tuple[str, int]]
) -> None:
    body = "<h1>The Acme Hotel</h1>" if topic == "guest_rooms" else ""
    data = await read(settings, page(body + "".join(f"<p>{line}</p>" for line in lines)), topic)
    assert rows(data) == expected


async def test_customers_do_not_count_for_the_company(settings: Settings) -> None:
    body = "<p>The managers assigned to our 5 rental homes are great and manage them well.</p>"
    data = await read(settings, page(body), "units_managed")
    assert not [row for row in data["claims"] if row["status"] == "stated"]


async def test_the_end_of_a_counter_is_no_number(settings: Settings) -> None:
    body = "<div><b data-start='2191' data-end='2202'></b> Locations</div>"
    assert not (await read(settings, page(body), "locations"))["claims"]


async def test_a_history_tells_of_earlier_years(settings: Settings) -> None:
    body = "".join(
        f"<h3>{year}</h3><p>Acme manages {number} hotels.</p>"
        for year, number in ((1990, 4), (2004, 40), (2012, 70))
    )
    data = await read(settings, page(body), "hotels_managed")
    assert {row["status"] for row in data["claims"]} == {"past"}


# --- a site that disagrees with itself


@pytest.mark.parametrize(
    ("topic", "lines", "numbers"),
    [
        ("founded", ["Founded in 1972.", "Acme was founded in 1970."], [1972, 1970]),
        ("locations", ["We have three offices.", "Our two offices are open."], [3, 2]),
        ("locations", ["We have 3 offices.", "We have more than 2 offices."], []),
        ("trucks", ["We run over 40 trucks.", "We run 45 trucks."], []),
        ("founded", ["Founded in 1972.", "Since 1972"], []),
        ("machines", ["We have 4 lathes.", "We have 6 lathes."], []),
    ],
)
async def test_two_answers_on_one_site(
    settings: Settings, topic: str, lines: list[str], numbers: list[int]
) -> None:
    data = await read(settings, page("".join(f"<p>{line}</p>" for line in lines)), topic)
    told = [n["low"] for found in data["disagreements"] for n in found["statements"]]
    assert sorted(told) == sorted(numbers)
    assert any("The site disagrees with itself" in n for n in data["notes"]) is bool(numbers)


# --- lists

_MACHINES = [
    "(5) Haas VF-2 Vertical Mill",
    "Okuma LB3000 Lathe",
    "2 Miller Spot Welders",
    "Amada 250 Ton Press Brake x 12 ft",
]


async def test_a_list_of_machines_is_counted(settings: Settings) -> None:
    items = "".join(f"<li>{line}</li>" for line in _MACHINES)
    site = {"/": page("", nav=link("/equipment")), "/equipment": page(f"<ul>{items}</ul>")}
    data = await read(settings, site, "machines")
    [row] = data["claims"]
    assert (row["status"], row["low"], row["bound"]) == ("counted", 9, "counted from a list")
    [found] = data["lists"]
    assert (found["counted"], found["count_is_a_floor"]) == (9, True)
    assert [item["quantity"] for item in found["items"]] == [5, None, 2, None]
    assert any("The count was made from the list" in note for note in data["notes"])
    sold = {"/": page("", nav=link("/used-equipment")), "/used-equipment": site["/equipment"]}
    assert not (await read(settings, sold, "machines"))["lists"]


async def test_a_stated_number_stands_before_a_count(settings: Settings) -> None:
    items = "".join(f"<li>{line}</li>" for line in _MACHINES)
    home = page("<p>We run 30 machines.</p>", nav=link("/equipment"))
    data = await read(settings, {"/": home, "/equipment": page(f"<ul>{items}</ul>")}, "machines")
    assert rows(data) == [("stated", 30), ("counted", 9)]


@pytest.mark.parametrize(
    ("body", "counted", "unit"),
    [
        (
            "<h3>Cessna 172</h3><p>N12ZZ</p><p>N34ZZ $180</p><h3>Piper Archer</h3><p>N56ZZ</p>",
            3,
            "aircraft listed by tail number",
        ),
        (
            "<table><tr><td>Cessna 172 Dual</td><td>$200</td></tr><tr><td>Cessna 172 Solo</td>"
            "<td>$150</td></tr><tr><td>Piper Archer</td><td>$210</td></tr></table>",
            None,
            None,
        ),
        (
            "<p>2 Cessna 172</p><p>Piper Archer</p><p>Diamond DA40</p>",
            4,
            "aircraft named in a list",
        ),
        ("<p>Wear an N95 mask.</p><p>Take road N12 or N4567.</p>", None, None),
    ],
)
async def test_a_fleet_page_is_counted(
    settings: Settings, body: str, counted: int | None, unit: str | None
) -> None:
    site = {"/": page("", nav=link("/fleet")), "/fleet": page(body)}
    data = await read(settings, site, "aircraft")
    found = [(row["counted"], row["unit"]) for row in data["lists"]]
    assert found == ([(counted, unit)] if counted else [])


# --- unknown programs behind buttons


@pytest.mark.parametrize(
    "text", ["Pay my bill", "Rent now", "My account", "Order online", "Check availability"]
)
async def test_a_button_to_an_unknown_program_is_shown(settings: Settings, text: str) -> None:
    data, _ = await ask(settings, page(link("https://go.globexsoft.example/x9", text)))
    [row] = data["unrecognised_links"]
    assert (row["url"], row["link_text"]) == ("https://go.globexsoft.example/x9", text)


async def test_scripts_behind_a_button_without_an_address(settings: Settings) -> None:
    head = "<script src='https://embed.globexsoft.example/w.js?k=1'></script>"
    body = "<button onclick='openWidget()'>Book online</button>"
    data, _ = await ask(settings, page(body, head=head))
    [row] = data["unrecognised_scripts"]
    assert row["url"] == "https://embed.globexsoft.example/w.js"
    assert row["button_text"] == "Book online"
    data, _ = await ask(settings, page("<p>Hello</p>", head=head))
    assert not data["unrecognised_scripts"]


# --- what a new sample of sites showed


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Acme was founded November 10, 2008.", [("stated", 2008)]),
        ("Our doors opened in September of 2021.", [("stated", 2021)]),
        ("1978 Founded by Lee Doe", [("stated", 1978)]),
        ("Acme, Inc. was founded in April 1992 by Lee Doe.", [("stated", 1992)]),
        ("Five generations of family leadership since 1901.", [("stated", 1901)]),
        ("For cabin owners. Family owned since 2003", [("stated", 2003)]),
        ("Family owned and operated since the 1950s", [("stated", 1950)]),
        ("We have been a preferred supplier of parts since 1966.", [("stated", 1966)]),
        ("Acme, your artisan baker and pastry maker since 1999.", [("stated", 1999)]),
        ("Since 1998, Acme has been designing copper work.", [("stated", 1998)]),
        ("Serving local rental-property owners since 1998", [("stated", 1998)]),
        # The number is true and says something else.
        ("A+ with the BBB since 2014.", []),
        ("Moving people state to state since 2012.", []),
        ("Senior technology leadership since 2008", []),
        ("We have been a dealer of Globex mowers since 1990.", []),
        ("Our family has owned and operated the resort since 1976.", [("mentions", 1976)]),
        ("Same family owners since 1986.", [("mentions", 1986)]),
        ("Acme Pharmacy, Mill Road opened on August 6, 2024.", [("mentions", 2024)]),
        ("Founded in 2001 by Lee Doe, who was building pools since the 1990s.", [("stated", 2001)]),
        ("Since August 10th, 2020 we have relocated our family business.", []),
        ("For over 40 years, we have been the rock clinics depend on.", [("mentions", 40)]),
        ("Founded in 2021, the Acme Foundation supports schools.", [("mentions", 2021)]),
        (
            "Acme is managed by Globex Homes, a family-owned company serving guests since 1974.",
            [("mentions", 1974)],
        ),
    ],
)
async def test_a_year_and_what_it_dates(
    settings: Settings, line: str, expected: list[tuple[str, int]]
) -> None:
    assert rows(await read(settings, page(f"<p>{line}</p>"), "founded")) == expected


async def test_a_decade_and_a_later_year_disagree(settings: Settings) -> None:
    body = "<p>Family owned since the 1950s.</p><p>Since 1995, Acme has been the first mover.</p>"
    data = await read(settings, page(body), "founded")
    [found] = data["disagreements"]
    assert [(s["low"], s["high"]) for s in found["statements"]] == [(1950, 1959), (1995, 1995)]
    data = await read(settings, page(body.replace("1995", "1953")), "founded")
    assert data["disagreements"] == []


@pytest.mark.parametrize(
    ("topic", "line", "expected"),
    [
        ("locations", "24 RESTAURANTS TO TOUR IN DAYTON", ("mentions", 24)),
        ("locations", "13 HOTTEST RESTAURANTS IN DAYTON", ("mentions", 13)),
        (
            "locations",
            "Beside the largest studio in the area, and two locations to serve you, we carry oak.",
            ("stated", 2),
        ),
        (
            "units_managed",
            "Acme manages a portfolio of over 70 associations comprised of townhouses.",
            ("stated", 70),
        ),
        (
            "units_managed",
            "We currently manage home rentals for over 75 properties in the valley.",
            ("stated", 75),
        ),
        ("guest_rooms", "Our 12-room inn offers a peaceful getaway.", ("stated", 12)),
        ("guest_rooms", "Our resort has 14 lakeside cottages.", ("stated", 14)),
        ("guest_rooms", "Acme includes 8 different bedroom suites.", ("stated", 8)),
        ("machines", "We run 225+ machine tools.", ("stated", 225)),
    ],
)
async def test_more_ways_to_count(
    settings: Settings, topic: str, line: str, expected: tuple[str, int]
) -> None:
    assert rows(await read(settings, page(f"<p>{line}</p>"), topic)) == [expected]


async def test_homes_inside_a_counted_number_of_properties(settings: Settings) -> None:
    line = "We currently manage two properties with 286 apartment units."
    data = await read(settings, page(f"<p>{line}</p>"), "units_managed")
    assert rows(data) == [("stated", 2), ("stated", 286)]
    line = "We manage buildings with 20 units."
    data = await read(settings, page(f"<p>{line}</p>"), "units_managed")
    assert rows(data) == [("mentions", 20)]


async def test_numbers_of_several_regions_are_parts(settings: Settings) -> None:
    body = "<p>We have 80 stores in Ohio.</p><p>We have 90 stores in Iowa.</p>"
    data = await read(settings, page(body), "locations")
    assert rows(data) == [("part", 80), ("part", 90)]


@pytest.mark.parametrize(
    ("line", "standard", "status"),
    [
        ("Audits conducted by accredited CMMC Third Party Assessors.", "CMMC", "mentions"),
        ("Before pursuing CMMC certification, contractors should plan.", "CMMC", "mentions"),
        (
            "Before pursuing a CMMC audit, contractors should talk to a firm like Acme.",
            "CMMC",
            "mentions",
        ),
        ("Acme suggests it if your firm is ISO 27001 compliant.", "ISO 27001", "mentions"),
        ("PCI DSS QSA and ASV, CREST accredited.", "PCI DSS", "mentions"),
        ("Acme is at CMMC Level 1 and working toward Level 2.", "CMMC", "pursuing"),
    ],
)
async def test_certificates_of_others(
    settings: Settings, line: str, standard: str, status: str
) -> None:
    data = await read(settings, page(f"<p>{line}</p>"), "security_compliance")
    assert rows(data, "standard", "status") == [(standard, status)]


async def test_a_name_that_the_domain_shortens(settings: Settings) -> None:
    home = page("<p>Birchwood Management was established in 1975.</p>")
    data, _ = await ask(
        settings,
        {"birchwoodmgt.example": {"/": home}},
        CLAIMS,
        "birchwoodmgt.example",
        topics=["founded"],
    )
    assert rows(data) == [("stated", 1975)]


async def test_the_common_end_of_the_titles_is_the_name(settings: Settings) -> None:
    def named(title: str, body: str) -> str:
        return f"<html><head><title>{title}Globex Bay</title></head><body>{body}{_FILLER}</body>"

    site = {
        "/": named(
            "Welcome to ",
            link("/about", "About") + link("/faq", "FAQ") + link("/contact", "Contact"),
        ),
        "/about": named("About us - ", "<p>Globex Bay has welcomed families since 1961.</p>"),
        "/faq": named("Questions - ", ""),
        "/contact": named("Contact - ", ""),
    }
    data = await read(settings, site, "founded")
    assert rows(data) == [("stated", 1961)]


async def test_pages_without_facts_are_not_read(settings: Settings) -> None:
    links = [("/login.aspx", "Log in"), ("/gift-cards", "Gift cards"), ("/search", "Search")]
    body = "".join(link(*pair) for pair in links) + link("/mission", "Our mission")
    data, web = await ask(
        settings,
        {"acme.example": {"/": page(body), "/mission": page("")}},
        CLAIMS,
        topics=["founded"],
    )
    assert web.asked == ["acme.example/", "acme.example/mission"]
    assert data["other_pages_not_read"] == []


async def test_a_long_page_of_a_domain_seller_is_parked(settings: Settings) -> None:
    text = "<p>Pay safely and own the name in a day.</p>" * 40
    html = f"<html><head><title>Acme.example is for sale</title></head><body>{text}</body></html>"
    assert (await read(settings, html, "founded"))["status"] == "parked"


async def test_unknown_links_leave_out_demos_and_long_lists(settings: Settings) -> None:
    body = "".join(link(f"https://globex.test/rentals/{n}", "Reserve") for n in range(9))
    body += link("https://tools.test/book-a-demo", "Book") + link("https://pay.test/x", "Pay")
    data, _ = await ask(settings, page(body))
    hosts = [row["url"].split("/")[2] for row in data["unrecognised_links"]]
    assert sorted(hosts) == ["globex.test"] * 3 + ["pay.test"]
