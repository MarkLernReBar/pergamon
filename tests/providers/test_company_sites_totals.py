"""Totals of a site's own search, types of aircraft, machine lists and offers to clients.

Every company and page here is made up.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_company_sites import CLAIMS, ask, link, page

from pergamon.config import Settings
from pergamon.providers import company_sites

_FOR_GUESTS = (
    "<p>Pick your vacation rental, choose check-in and check-out and see how many guests it sleeps "
    "per night.</p>"
)
_FOR_TENANTS = "<p>Tenants pay rent online, sign a lease and send maintenance requests.</p>"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


async def read(settings: Settings, site: Any, topic: str, **more: Any) -> dict[str, Any]:
    data, _ = await ask(settings, site, CLAIMS, topics=[topic], **more)
    return data


def rows(data: dict[str, Any], *keys: str) -> list[tuple[Any, ...]]:
    return [tuple(row[key] for key in keys or ("status", "low", "high")) for row in data["claims"]]


# --- homes managed


@pytest.mark.parametrize(
    "line",
    [
        "147 properties available",
        "147 results",
        "Showing 1-21 of 147 results.",
        "147 homes",
        "Search results: 147 vacation rentals found",
    ],
)
async def test_the_list_of_homes_is_read_and_its_total_is_labelled(
    settings: Settings, line: str
) -> None:
    site = {
        "/": page(_FOR_GUESTS, nav=link("/our-vacation-rentals")),
        "/our-vacation-rentals": page(f"<div>{line}</div><h3>Heron House</h3><p>Sleeps 8</p>"),
    }
    data = await read(settings, site, "units_managed")
    assert rows(data, "status", "low", "high", "bound") == [
        ("listed", 147, 147, "counted by the site's search")
    ]
    assert "own search" in data["claims"][0]["status_reason"]
    assert data["topics"] == {"units_managed": "listed"}
    assert any("marked listed" in note for note in data["notes"])


async def test_the_largest_search_total_counts(settings: Settings) -> None:
    site = {
        "/": page(_FOR_GUESTS, nav=link("/rentals") + link("/rentals/lake-homes")),
        "/rentals": page("<div>90 properties available</div>"),
        "/rentals/lake-homes": page("<div>12 properties available</div>"),
    }
    assert rows(await read(settings, site, "units_managed")) == [("listed", 90, 90)]


@pytest.mark.parametrize("path", ["/search", "/pet-friendly-rentals"])
async def test_a_page_for_some_homes_counts_only_a_part(settings: Settings, path: str) -> None:
    site = {"/": page(_FOR_GUESTS, nav=link(path)), path: page("<div>9 homes</div>")}
    status = "listed" if path == "/search" else "part"
    assert rows(await read(settings, site, "units_managed")) == [(status, 9, 9)]


async def test_islands_are_places_and_no_homes(settings: Settings) -> None:
    home = page(
        "<p>Acme offers vacation rentals throughout all three island communities.</p>",
        title="Acme Vacation Rentals",
    )
    data = await read(settings, home, "units_managed")
    assert [row["status"] for row in data["claims"]] == ["mentions"]


async def test_a_link_to_all_homes_names_their_number(settings: Settings) -> None:
    home = page(_FOR_GUESTS + "<p>View all 49 homes</p>")
    assert rows(await read(settings, home, "units_managed")) == [("listed", 49, 49)]


async def test_new_homes_are_a_part_of_all_homes(settings: Settings) -> None:
    home = page("<p>5 new properties in the portfolio!</p>", title="Acme Vacation Rentals")
    data = await read(settings, home, "units_managed")
    assert [row["status"] for row in data["claims"]] == ["mentions"]


async def test_a_statement_stays_a_statement_beside_a_search_total(settings: Settings) -> None:
    site = {
        "/": page(_FOR_GUESTS, nav=link("/rentals")),
        "/rentals": page("<p>We manage 160 vacation homes.</p><div>147 properties available</div>"),
    }
    data = await read(settings, site, "units_managed")
    assert rows(data) == [("stated", 160, 160), ("listed", 147, 147)]
    assert data["topics"] == {"units_managed": "stated"}


@pytest.mark.parametrize(
    ("home", "line"),
    [
        (_FOR_TENANTS, "4 properties were found"),  # homes that are free now
        (_FOR_GUESTS, "Showing 0 of 0 results."),
        (_FOR_GUESTS, "12 homes</div><div>North Bay</div><div>30 homes"),  # one number a place
    ],
)
async def test_other_counts_of_a_list_are_no_total(
    settings: Settings, home: str, line: str
) -> None:
    site = {"/": page(home, nav=link("/rentals")), "/rentals": page(f"<div>{line}</div>")}
    data = await read(settings, site, "units_managed")
    assert not [row for row in data["claims"] if row["status"] == "listed"]


async def test_a_page_with_homes_to_let_now_says_so(settings: Settings) -> None:
    site = {
        "/": page(_FOR_TENANTS, nav=link("/available-rentals")),
        "/available-rentals": page("<div>14 properties available</div>"),
    }
    data = await read(settings, site, "units_managed")
    assert all(row["status"] == "mentions" for row in data["claims"])
    assert all("free now" in row["status_reason"] for row in data["claims"])


@pytest.mark.parametrize(
    ("sentence", "low"),
    [
        ("Acme Management services more than 1,200 units in the cities of Alton and Bexley.", 1200),
        ("Acme is responsible for the daily operations of over 45 private homes.", 45),
        ("We serve more than 300 units.", 300),
        ("Acme Rentals of North Bay presents a selection of more than 170 vacation rentals.", 170),
        ("Acme is proud to represent more than 1,500 community associations.", 1500),
        ("Our $500M+ portfolio holds over 90 homes.", 90),
    ],
)
async def test_more_than_is_a_value_with_a_lower_bound(
    settings: Settings, sentence: str, low: int
) -> None:
    home = page(f"<p>{sentence}</p>", title="Acme Property Management")
    data = await read(settings, home, "units_managed")
    assert rows(data, "status", "low", "high", "bound") == [("stated", low, None, "at least")]


@pytest.mark.parametrize(
    "sentence",
    [
        "Homes cost $900 a month and we have seen more than 1,200 units sold in town.",
        "This rare vacation rental is spread across two private homes.",
    ],
)
async def test_other_homes_are_no_count_of_the_company(settings: Settings, sentence: str) -> None:
    data = await read(settings, page(f"<p>{sentence}</p>"), "units_managed")
    assert not [row for row in data["claims"] if row["status"] == "stated"]


async def test_a_name_of_the_same_family_is_the_company(settings: Settings) -> None:
    home = page("<p>Birch Management services more than 1,200 units.</p>").replace("Acme", "Home")
    data, _ = await ask(
        settings, {"/": home}, CLAIMS, topics=["units_managed"], host="birchcompanies.example"
    )
    assert rows(data) == [("stated", 1200, None)]


# --- machines


async def test_every_machine_group_of_a_sentence_counts(settings: Settings) -> None:
    body = "<p>With five milling centers and six lathes, we can handle larger parts.</p>"
    data = await read(settings, page(body), "machines")
    assert sorted(rows(data, "status", "low", "unit")) == [
        ("stated", 5, "milling centers"),
        ("stated", 6, "lathes"),
    ]


async def test_equipped_with_speaks_of_the_shop(settings: Settings) -> None:
    body = "<p>Equipped with 3 lathe machines and 7 CNC milling machines, we take any job.</p>"
    data = await read(settings, page(body), "machines")
    assert sorted(rows(data)) == [("stated", 3, 3), ("stated", 7, 7)]


@pytest.mark.parametrize(
    ("lines", "counted"),
    [
        (["Mazak QTN 450", "Mazak VCN 510", "OKUMA MULTUS B400"], 3),
        (["MATSUURA MX-520", "DMG MORI NHX 5000", "HAAS VF-2", "Haas ST-30"], 4),
        (["Mazak QTN 450", "Mazak VCN 510"], None),
        (["Mazak", "Okuma", "Haas"], None),  # makes that a shop knows, without models
        (["Mazak QTN 450", "We ship to all states.", "Haas VF-2", "Call us.", "Okuma B400"], None),
    ],
)
async def test_models_in_a_row_on_a_home_page_are_a_list(
    settings: Settings, lines: list[str], counted: int | None
) -> None:
    body = "".join(f"<p>{line}</p>" for line in lines)
    data = await read(settings, page(body), "machines")
    assert [row["counted"] for row in data["lists"]] == ([counted] if counted else [])


async def test_a_number_beside_a_machine_is_not_always_its_count(settings: Settings) -> None:
    lines = [
        "(2) Haas VF-2 Vertical Mills",
        "Hurco CNC Mill (16) position tool changer",
        "Mazak AJV-35 CNC (8) 16\u201d pallets",
        "Haas ST-30 Lathe",
        "Blanchard Grinding up to 86 Inch Diameter",
    ]
    site = {
        "/": page("", nav=link("/equipment")),
        "/equipment": page("".join(f"<p>{line}</p>" for line in lines)),
    }
    data = await read(settings, site, "machines")
    assert [row["counted"] for row in data["lists"]] == [5]


@pytest.mark.parametrize(
    "line", ["(1) Machine Shop with 5 Ton Bridge Crane", "2 spindle machines plus Y axis"]
)
async def test_a_shop_and_a_kind_of_machine_are_no_count(settings: Settings, line: str) -> None:
    assert rows(await read(settings, page(f"<p>{line}</p>"), "machines")) == []


# --- aircraft


async def fleet(settings: Settings, *lines: str) -> dict[str, Any]:
    body = "".join(f"<p>{line}</p>" for line in lines)
    site = {"/": page("", nav=link("/fleet")), "/fleet": page(body)}
    return await read(settings, site, "aircraft")


async def test_types_of_aircraft_are_no_count_of_aircraft(settings: Settings) -> None:
    data = await fleet(
        settings, "Cessna 152", "Cessna 172 Dual $198", "Piper Arrow", "Pilatus PC-12"
    )
    assert rows(data, "status", "low", "high", "unit") == [
        ("types_only", None, None, "aircraft types named in a list")
    ]
    assert "4 types" in data["claims"][0]["status_reason"]
    assert data["topics"] == {"aircraft": "types_only"}
    assert data["lists"][0]["unit"] == "aircraft types named in a list"
    assert any("no number of aircraft" in note for note in data["notes"])


@pytest.mark.parametrize(
    ("lines", "counted"),
    [
        (["2008 Cessna 172R", "2003 Cessna 172R", "1999 Cessna 172SP"], 3),
        (["2 Cessna 172", "1 Piper Archer", "1 Diamond DA40"], 4),
        (
            ["2 Robinson R22", "1 Robinson R44", "1 Robinson R66", "Robinson R22 and R44"],
            4,
        ),  # with its heading
    ],
)
async def test_years_and_numbers_stand_for_planes(
    settings: Settings, lines: list[str], counted: int
) -> None:
    data = await fleet(settings, *lines)
    assert [(row["counted"], row["unit"]) for row in data["lists"]] == [
        (counted, "aircraft named in a list")
    ]


async def test_two_groups_of_planes_are_one_fleet(settings: Settings) -> None:
    data = await fleet(
        settings, "Our fleet consists of 8 Piper Cherokee aircraft and 5 Navajo Twins."
    )
    assert rows(data) == [("stated", 13, 13)]
    data = await fleet(settings, "Our fleet consists of 8 Cessna aircraft and 2 Alton Hangars.")
    assert rows(data) == [("stated", 8, 8)]


# --- standards that a firm sells


@pytest.mark.parametrize(
    "sentence",
    [
        "We conduct gap assessments aligned with NIST 800-171 and CMMC 2.0 Level 2, providing a "
        "clear path to compliance.",
        "Our CMMC gap analysis shows your path to compliance.",
        "We architect audit-ready environments tailored for complete CMMC and NIST 800-171 "
        "compliance.",
        "We ensure secure, compliant deployment aligned with CMMC and NIST SP 800-171 from day 1.",
        "Our experts focus on maintaining CMMC certification for defense suppliers.",
        "Our roadmap takes contractors to CMMC certification.",
        "CMMC is not simply a one-time exercise.",
        "60 companies use Acme to comply with CMMC Level 2 requirements.",
        "With Acme we were able to simplify the process of NIST 800-171 compliance.",
        "Our mock assessment follows the same method as a formal CMMC Level 2 certification.",
        "Certified CMMC Templates",
        "Acme is a strategic choice for any organization pursuing CMMC Level 2 certification.",
        "Explore our CMMC compliance planning guides.",
        "Failure to meet CMMC standards can end in lost contracts.",
        "Our team helps organizations document their work while preparing for CMMC Level 2.",
    ],
)
async def test_an_offer_to_clients_is_no_standard_of_the_firm(
    settings: Settings, sentence: str
) -> None:
    data = await read(settings, page(f"<p>{sentence}</p>"), "security_compliance")
    assert data["claims"]
    assert {row["status"] for row in data["claims"]} == {"mentions"}


@pytest.mark.parametrize(
    ("sentence", "status"),
    [
        ("Acme is CMMC Level 2 certified and helps you prepare for your own audit.", "certified"),
        (
            "Acme has achieved Cybersecurity Maturity Model Certification (CMMC) Level 2.",
            "certified",
        ),
        ("Acme is SOC 2 Type 2 audited, and that changes how we prepare you.", "audited"),
        ("We are SOC 2 Type 2 audited.", "audited"),
        ("CMMC Level 2 CertifiedCAGE 0AA00", "certified"),  # two boxes that run together
        ("As a CMMC Level 2 certified company, we can guide your team.", "certified"),
    ],
)
async def test_what_the_firm_holds_stands_beside_an_offer(
    settings: Settings, sentence: str, status: str
) -> None:
    data = await read(settings, page(f"<p>{sentence}</p>"), "security_compliance")
    assert {row["status"] for row in data["claims"]} == {status}


# --- a company name that holds the counted word


@pytest.mark.parametrize(
    ("line", "low"),
    [
        ("80 Acme Shop Locations", 80),
        ("We have 80 Acme Shop locations.", 80),
        ("80 Acme Shops", 80),
    ],
)
async def test_the_name_of_the_company_can_hold_the_counted_word(
    settings: Settings, line: str, low: int
) -> None:
    home = page(f"<p>{line}</p>").replace("<title>Acme</title>", "<title>Acme Shop</title>")
    data, _ = await ask(
        settings, {"/": home}, CLAIMS, topics=["locations"], host="acmeshop.example"
    )
    assert rows(data) == [("stated", low, low)]
    assert data["claims"][0]["quote"].strip(".") in line


async def test_a_quantity_in_a_list_of_machines_is_not_the_total(settings: Settings) -> None:
    rows_of_list = "".join(
        f"<tr><td>{name}</td><td>{size}</td><td>{note}</td></tr>"
        for name, size, note in (
            ("Haas VF-3 CNC mill", '40" x 20"', ""),
            ("Mazak QT-250 CNC lathe", '18" x 39"', "2 machines, with bar feeder"),
            ("Okuma MB-46 CNC mill", '22" x 18"', ""),
            ("Doosan Puma CNC lathe", '14" x 30"', ""),
        )
    )
    site = {
        "/": page("", nav=link("/equipment"), title="Acme Machine Shop"),
        "/equipment": page(f"<table>{rows_of_list}</table><p>2 Machines, 5 axis with probe</p>"),
    }
    data = await read(settings, site, "machines")
    assert not [row for row in data["claims"] if row["status"] == "stated" and row["low"] == 2]
    assert data["topics"] == {"machines": "counted"}


async def test_simulators_are_no_planes(settings: Settings) -> None:
    home = page("<p>We have 10 planes and two Redbird simulators.</p>", title="Acme Flight School")
    data = await read(settings, home, "aircraft")
    assert ("stated", 10, 10) in rows(data)
    assert not [row for row in data["claims"] if row["low"] == 12]
