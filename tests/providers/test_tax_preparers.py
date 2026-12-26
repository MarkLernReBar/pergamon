from __future__ import annotations

import csv
import io
import zipfile
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.tax_preparers import build_adapters

PEOPLE = "preparers.search"
FIRMS = "firms.search"
AREAS = "areas.rank"
COLUMNS = (
    "LAST_NAME First_NAME MIDDLE_NAME SUFFIX DBA BUS_ADDR_LINE1 BUS_ADDR_LINE2 BUS_ADDR_LINE3 "
    "BUS_ADDR_CITY BUS_ST_CODE BUS_ADDR_ZIP BUS_CNTRY_CDE WEBSITE BUS_PHNE_NBR PROFESSION "
    "AFSP_Indicator"
).split()


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def _row(last: str, first: str = "Pat", **changes: str) -> dict[str, str]:
    row = dict.fromkeys(COLUMNS, "") | {
        "LAST_NAME": last,
        "First_NAME": first,
        "BUS_ADDR_LINE1": f"{len(last)} {last} Lane",
        "BUS_ADDR_CITY": "Dover",
        "BUS_ST_CODE": "DE",
        "BUS_ADDR_ZIP": "19901",
        "AFSP_Indicator": "N",
    }
    names = {"city": "BUS_ADDR_CITY", "zip": "BUS_ADDR_ZIP", "site": "WEBSITE", "name": "DBA"}
    names |= {"phone": "BUS_PHNE_NBR", "held": "PROFESSION", "street": "BUS_ADDR_LINE1"}
    names |= {"state": "BUS_ST_CODE", "season": "AFSP_Indicator", "middle": "MIDDLE_NAME"}
    names |= {"line2": "BUS_ADDR_LINE2", "line3": "BUS_ADDR_LINE3", "country": "BUS_CNTRY_CDE"}
    return row | {names.get(key, key): value for key, value in changes.items()}


def _office(last: str, **changes: str) -> dict[str, str]:
    """Someone at the invented firm Oakmoor."""
    base = {"name": "Oakmoor & Finch, LLP", "site": "www.oakmoor.example", "held": "CPA"}
    base |= {"phone": "(302) 555-0100", "street": "10 Mill Road", "line2": "Suite 4"}
    return _row(last, **(base | changes))


def _delaware() -> list[dict[str, str]]:
    return [
        _office("Abel"),
        _office("Birch", name="OAKMOOR AND FINCH", site="https://oakmoor.example/team", held="EA"),
        _office("Cole", name="Oakmoor", site="oakmoor.example", held="", street="10 Mill Rd"),
        # The website joins the same name in two cities.
        _office("Dorn", city="Lewes", zip="19958-1234", street="PO Box 9", held="CPA,EA"),
        # Without a business name the website or the phone decides.
        _row("Esker", site="oakmoor.example", held="ATTY"),
        _row("Fenn", phone="302.555.0100", season="Y"),
        # The same distinct name in one city is one firm. In another city it is not.
        _row("Gale", name="Tidewater Books", phone="302-555-0111", site="tidewater.example"),
        _row("Hart", name="Tidewater Books Inc", phone="302-555-0112"),
        _row("Ives", name="Tidewater Books", city="LEWES", zip="19958"),
        # A general name needs the same phone.
        _row("Jute", name="Tax Services", phone="302-555-0120"),
        _row("Kerr", name="TAX SERVICE, S", phone="302-555-0121"),
        _row("Lamb", name="Tax Services", phone="302-555-0120"),
        # A shared site, a filler name and a filler phone link nobody.
        _row("Moss", name="Self-Employed", site="www.facebook.com/moss", phone="9999999999"),
        _row("Nash", name="self employed", site="facebook.com/nash", phone="999-999-9999"),
        _row("O'Dell Reyes", "Zoë", name="Quillon EIN: 12-3456789", phone="123456789"),
        _row("Pine", name="Reeve dba Oakmoor & Finch", phone="1-302-555-0100", city="Dovr"),
        _row("Quist", "Ann", city="FT LEWISTON", zip="19902", middle="Bo", line3="Fort Lewiston"),
        _row("Rusk", "Ann", city="Fort Lewiston", zip="19902", line2="P01234567 Unit 2"),
        _row("Stone", city="Lewes Beach", zip="19958", phone="302-555-01001"),
        _row("Stone", "Jon", city="Lewes Beach", zip="19958", held="NEW", site="123456789.example"),
    ]


def _pack(rows: list[dict[str, str]], *, columns: list[str] = COLUMNS, made: int = 2026) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, quoting=csv.QUOTE_ALL)
    writer.writerow(columns)
    writer.writerows([row[column] for column in columns] for row in rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("foia-test-extract.csv", (made, 8, 14, 6, 12, 0))
        archive.writestr(info, text.getvalue().encode("cp1252"))
    return out.getvalue()


class Site:
    def __init__(self, **files: Any) -> None:
        self.files = {"delaware": _pack(_delaware())} | files
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.irs.gov"
        slug = request.url.path.removeprefix("/pub/foia/foia-").removesuffix("-extract.zip")
        self.asked.append(slug)
        content = self.files.get(slug, self.files.get("other"))
        if content is None:
            return httpx.Response(404)
        return httpx.Response(
            200, content=content, headers={"last-modified": "Fri, 23 Oct 2026 22:32:28 GMT"}
        )


class Desk:
    def __init__(self, settings: Settings, site: Site) -> None:
        self.site = site
        http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
        self.adapter = build_adapters(settings, http)[0]

    async def ask(self, capability: str, **options: Any) -> Any:
        return await call_adapter(self.adapter, capability, options)


@pytest.fixture
def desk(settings: Settings) -> Desk:
    return Desk(settings, Site())


def _names(result: Any) -> list[str]:
    return [person["last_name"] for person in result.data["preparers"]]


async def test_a_person_has_every_published_field(desk: Desk) -> None:
    result = await desk.ask(PEOPLE, city="Dover, DE", name="Abel")
    assert result.data["preparers"] == [
        {
            "name": "Pat Abel",
            "first_name": "Pat",
            "middle_name": None,
            "last_name": "Abel",
            "suffix": None,
            "business_name": "Oakmoor & Finch, LLP",
            "credentials": ["CPA"],
            "filing_season_program": False,
            "phone": "302-555-0100",
            "phone_may_be_personal": False,
            "website": "www.oakmoor.example",
            "domain": "oakmoor.example",
            "street_address": "10 Mill Road, Suite 4",
            "city": "Dover",
            "state": "DE",
            "zip": "19901",
            "country": "US",
            "address_may_be_home": False,
            "firm": "Oakmoor & Finch, LLP",
            "firm_preparers": 7,
        }
    ]
    data = result.data
    assert (data["count"], data["total"], data["firms"], data["area"]) == (1, 1, 1, "Delaware")
    assert (data["file_date"], data["posted_date"]) == ("2026-08-14", "2026-10-23")
    assert "dated 2026-08-14 and was posted on 2026-10-23" in data["note"]
    assert "does not prove quality" in data["note"]
    assert result.source_urls[0] == "https://www.irs.gov/pub/foia/foia-delaware-extract.zip"
    item = result.primitives[0]
    assert item.id == "irs-tax-preparers:preparer:delaware:2026-08-14:1"
    assert item.roles == ["Tax preparer", "CPA"]
    assert item.affiliations == ["Oakmoor & Finch, LLP"]
    assert item.summary == "CPA. Dover, DE. 302-555-0100"
    assert desk.site.asked == ["delaware"]


async def test_firms_are_grouped_by_name_then_website_then_phone(desk: Desk) -> None:
    result = await desk.ask(FIRMS, state="DE")
    firms = {firm["name"]: firm for firm in result.data["firms"]}
    top = result.data["firms"][0]
    assert (top["name"], top["preparers"], top["name_from"]) == (
        "Oakmoor & Finch, LLP",
        7,
        "business name",
    )
    assert top["credentials"] == {"CPA": 2, "enrolled agent": 2, "attorney": 1}
    assert (top["no_credential"], top["filing_season_program"]) == (3, 1)
    assert (top["phone"], top["preparers_at_phone"]) == ("302-555-0100", 6)
    assert (top["street_address"], top["preparers_at_address"]) == ("10 Mill Road, Suite 4", 3)
    assert (top["city_count"], top["cities"]) == (2, {"Dover": 6, "Lewes": 1})
    assert top["domain"] == "oakmoor.example"
    sizes = sorted((f["name"], f["preparers"]) for f in result.data["firms"] if "T" in f["name"])
    assert sizes == [
        ("TAX SERVICE, S", 1),
        ("Tax Services", 2),
        ("Tidewater Books", 1),
        ("Tidewater Books Inc", 2),
    ]
    # People with a filler name stay apart and lend the firm their own name.
    assert firms["Pat Moss"]["name_from"] == "preparer"
    assert firms["Pat Nash"]["preparers"] == 1
    assert result.data["total"] == len(result.data["firms"]) == 12
    assert result.data["preparers"] == 20
    assert result.data["firms_with_one_preparer"] == 9
    item = result.primitives[0]
    assert item.identifiers == {"domain": "oakmoor.example"}
    assert item.summary.startswith("Preparers: 7. CPA")


async def test_a_firm_counts_only_the_area_searched(desk: Desk) -> None:
    result = await desk.ask(FIRMS, state="DE", city="lewes", sort="name")
    rows = [(f["name"], f["preparers"], f["preparers_in_file"]) for f in result.data["firms"]]
    assert rows == [("Oakmoor & Finch, LLP", 1, 7), ("Tidewater Books", 1, 1)]
    assert "Longer city names are not included: Lewes Beach." in result.data["note"]
    ranked = await desk.ask(FIRMS, state="DE", credentials=["lawyer", "EA"], limit=1)
    assert ranked.data["firms"][0]["preparers_with_asked_credentials"] == 3
    assert ranked.data["total"] == 1


async def test_tax_numbers_are_never_returned(desk: Desk) -> None:
    result = await desk.ask(PEOPLE, state="DE", limit=100)
    text = result.model_dump_json()
    assert not any(number in text for number in ("3456789", "123456789", "01234567"))
    rows = {row["name"]: row for row in result.data["preparers"]}
    assert rows["Zoë O'Dell Reyes"]["business_name"] == "Quillon"
    assert rows["Zoë O'Dell Reyes"]["phone"] is None
    assert rows["Ann Rusk"]["street_address"] == "4 Rusk Lane, Unit 2"
    assert rows["Jon Stone"]["website"] is None


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("Quillon LLC (EIN 12-3456789)", "Quillon LLC"),
        ("Quillon, EIN(12-3456789)", "Quillon"),
        ("Quillon 123-45-6789", "Quillon"),
        ("Quillon 123 45 6789", "Quillon"),
        ("SSN: 123456789", None),
        ("Quillon Suite 100-20 3000", "Quillon Suite 100-20 3000"),
        ("All in 1 Einstein Tax", "All in 1 Einstein Tax"),
    ],
)
async def test_only_tax_numbers_leave_a_name(
    settings: Settings, typed: str, shown: str | None
) -> None:
    desk = Desk(settings, Site(delaware=_pack([_row("Abel", name=typed)])))
    result = await desk.ask(PEOPLE, state="DE")
    assert result.data["preparers"][0]["business_name"] == shown


async def test_labels_mark_contacts_that_may_be_personal(desk: Desk) -> None:
    result = await desk.ask(PEOPLE, state="DE", limit=100)
    rows = {row["last_name"]: row for row in result.data["preparers"]}
    assert rows["Gale"]["phone_may_be_personal"] is True
    assert rows["Gale"]["address_may_be_home"] is True
    assert rows["Dorn"]["address_may_be_home"] is False  # a post office box
    assert rows["Cole"]["address_may_be_home"] is False  # Rd and Road are one building
    assert rows["Ives"]["phone_may_be_personal"] is False  # no phone given
    assert rows["Moss"]["phone"] is None
    assert (rows["Moss"]["website"], rows["Moss"]["domain"]) == ("www.facebook.com/moss", None)
    assert "address_may_be_home" in result.data["note"]


@pytest.mark.parametrize(
    "typed",
    ["zoe odell-reyes", "O'Dell Reyes, Zoë", "ODELLREYES", "Zoe Reyes", "Z. O'Dell Reyes", "Reyes"],
)
async def test_people_are_found_however_the_name_is_typed(desk: Desk, typed: str) -> None:
    result = await desk.ask(PEOPLE, state="Delaware", name=typed)
    assert _names(result) == ["O'Dell Reyes"]


async def test_a_middle_name_may_be_missing_but_not_wrong(desk: Desk) -> None:
    assert _names(await desk.ask(PEOPLE, state="DE", name="Ann Marie Rusk")) == ["Rusk"]
    assert _names(await desk.ask(PEOPLE, state="DE", name="Zed Marie Rusk")) == []
    assert _names(await desk.ask(PEOPLE, state="DE", name="Ann B Quist")) == ["Quist"]
    assert _names(await desk.ask(PEOPLE, state="DE", name="Ann Marie Quist")) == []
    assert _names(await desk.ask(PEOPLE, state="DE", name="Mr. Pat Fenn Jr.")) == ["Fenn"]
    missed = await desk.ask(PEOPLE, state="DE", name="Robin Stone")
    assert "2 people in this file have the last name Stone." in missed.data["note"]
    missed = await desk.ask(PEOPLE, state="DE", name="Quisst")
    assert "Close last names are Quist." in missed.data["note"]


@pytest.mark.parametrize("typed", ["oakmoor finch", "OAKMOOR & FINCH INC.", "Oak Moor Finch"])
async def test_firms_are_found_however_the_name_is_typed(desk: Desk, typed: str) -> None:
    result = await desk.ask(FIRMS, state="DE", firm=typed)
    assert [firm["preparers"] for firm in result.data["firms"]] == [7]
    assert result.data["firms"][0]["matched_name"] == "Oakmoor & Finch, LLP"
    people = await desk.ask(PEOPLE, state="DE", firm=typed)
    assert people.data["total"] == 7


async def test_a_wrong_firm_name_gets_close_names(desk: Desk) -> None:
    result = await desk.ask(FIRMS, state="DE", firm="Tidewatr Books")
    assert result.data["firms"] == []
    assert "Close names are Tidewater Books" in result.data["note"]
    assert "Without the firm filter the number of firms is 12." in result.data["note"]


async def test_a_name_few_people_use_ranks_last_and_brings_only_them(settings: Settings) -> None:
    rows = [_office(f"Staff{n}") for n in range(25)]
    rows += [_office("Vale", name="Vale Harbor"), _row("Wick", name="Harbor Notary Group")]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    result = await desk.ask(FIRMS, state="DE", firm="harbor")
    assert [firm["name"] for firm in result.data["firms"]] == [
        "Harbor Notary Group",
        "Oakmoor & Finch, LLP",
    ]
    assert result.data["firms"][1]["matched_name"] == "Vale Harbor"
    assert result.data["firms"][1]["other_names"] == []
    people = await desk.ask(PEOPLE, state="DE", firm="harbor")
    assert _names(people) == ["Vale", "Wick"]
    assert "the others there do not count: Oakmoor & Finch, LLP." in people.data["note"]


async def test_a_name_few_people_use_counts_the_same_everywhere(settings: Settings) -> None:
    rows = [_office(f"Staff{n}") for n in range(50)]
    rows += [
        _office("Vale", name="Vale Harbor Inc.", phone="302-555-0199", street="7 Quay Street"),
        _office("Wick", name="Vale Harbor Inc.", city="Lewes", zip="19958", phone=""),
    ]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    people = await desk.ask(PEOPLE, state="DE", firm="Vale Harbor")
    areas = await desk.ask(AREAS, state="DE", firm="Vale Harbor")
    assert people.data["total"] == areas.data["preparers"] == 2
    assert {a["city"]: a["preparers"] for a in areas.data["areas"]} == {"Dover": 1, "Lewes": 1}
    result = await desk.ask(FIRMS, state="DE", firm="Vale Harbor")
    firm = result.data["firms"][0]
    assert (firm["name"], firm["preparers"]) == ("Oakmoor & Finch, LLP", 52)
    assert (firm["matched_name"], firm["preparers_with_matched_name"]) == ("Vale Harbor Inc.", 2)
    assert (firm["phone"], firm["street_address"]) == ("302-555-0199", "7 Quay Street, Suite 4")
    assert (
        "Only 2 of the 52 preparers in the firm Oakmoor & Finch, LLP give the name Vale Harbor Inc."
        in result.data["note"]
    )
    # A firm with nobody of that name in the city is no answer there.
    away = await desk.ask(FIRMS, state="DE", zip="19958", firm="Oakmoor")
    assert [firm["preparers_with_matched_name"] for firm in away.data["firms"]] == [0]
    rows[-1] = _office("Wick", city="Lewes", zip="19958")
    desk = Desk(settings, Site(delaware=_pack(rows)))
    assert (await desk.ask(FIRMS, city="Lewes, DE", firm="Vale Harbor")).data["firms"] == []


async def test_a_typed_firm_name_matches_whole_words(settings: Settings) -> None:
    names = ["The Taxman", "Tax Man Inc", "Reeve Tax Management", "Smith's Ledger", "Goldsmith Co"]
    names += ["Vale Smith", "JacksonReeve", "Wick Partners LLC DBA Quillon"]
    rows = [_row(f"P{n}", name=name) for n, name in enumerate(names)]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    for typed, found in {
        "the tax man": {"The Taxman", "Tax Man Inc"},
        "Taxman": {"The Taxman", "Tax Man Inc"},
        "smith": {"Smith's Ledger", "Vale Smith"},
        "Smiths Ledger": {"Smith's Ledger"},
        "Jackson Reeve": {"JacksonReeve"},
        "management": {"Reeve Tax Management"},
        "Wick Partners": {"Wick Partners LLC DBA Quillon"},
        "Quillon": {"Wick Partners LLC DBA Quillon"},
    }.items():
        people = await desk.ask(PEOPLE, state="DE", firm=typed)
        assert {row["business_name"] for row in people.data["preparers"]} == found, typed
        firms = await desk.ask(FIRMS, state="DE", firm=typed)
        assert firms.data["preparers"] == len(found)


async def test_firms_with_the_same_name_stay_apart(settings: Settings) -> None:
    def shop(last: str, city: str, site: str = "", name: str = "Reeve Ledgers") -> dict[str, str]:
        return _row(
            last, name=name, city=city, zip="19901" if city == "Dover" else "19958", site=site
        )

    async def sizes(*rows: dict[str, str]) -> list[int]:
        desk = Desk(settings, Site(delaware=_pack(list(rows))))
        found = (await desk.ask(FIRMS, state="DE")).data["firms"]
        return [firm["preparers"] for firm in found]

    # Two sites with the same number of people. Neither is the site of the name.
    split = [shop("A", "Dover", "reeve.example"), shop("B", "Dover", "reeve.example")]
    split += [shop("C", "Lewes", "ledgers.example"), shop("D", "Lewes", "ledgers.example")]
    assert await sizes(*split, shop("E", "Dover"), shop("F", "Milton")) == [3, 2, 1]
    # A site that only one person gives also counts against the first one.
    lone = [shop("C", "Lewes", "reeve.example"), shop("D", "Milton", "vale.example")]
    lone += [shop("E", "Milton", "wick.example"), shop("F", "Milton", "yew.example")]
    assert await sizes(*split[:2], *lone) == [3, 3]
    # Everyone with the site is in one city, so it says nothing about other cities.
    assert await sizes(*split[:2], shop("C", "Lewes"), shop("D", "Milton")) == [2, 1, 1]
    # People in two cities give the site, so it joins the third.
    joined = [split[0], shop("B", "Lewes", "us.reeve.example"), shop("C", "Lewes", "reeve.example")]
    assert await sizes(*joined, shop("D", "Milton")) == [4]
    # Law Firm is no name. Its people go where their site belongs.
    laws = [shop("A", "Dover", "reeve.example", "Law Firm"), shop("B", "Dover", "", "Law Firm")]
    laws += [shop("C", "Dover", "vale.example", "Law Firm"), shop("D", "Dover", "vale.example")]
    assert await sizes(*laws) == [2, 1, 1]


async def test_a_firm_has_the_name_used_in_the_area(settings: Settings) -> None:
    rows = [_office(f"Staff{n}") for n in range(3)]
    rows += [_office(f"Clerk{n}", name="Oakmoor South", city="Lewes", zip="19958") for n in (1, 2)]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    whole = (await desk.ask(FIRMS, state="DE")).data["firms"][0]
    assert (whole["name"], whole["other_names"]) == ("Oakmoor & Finch, LLP", ["Oakmoor South"])
    lewes = (await desk.ask(FIRMS, city="Lewes, DE")).data["firms"][0]
    assert (lewes["name"], lewes["other_names"]) == ("Oakmoor South", ["Oakmoor & Finch, LLP"])
    assert (lewes["preparers"], lewes["preparers_in_file"]) == (2, 5)


async def test_spellings_of_a_city_are_joined(desk: Desk) -> None:
    for typed in ("Ft. Lewiston", "fort lewiston", "Fort Lewistn"):
        result = await desk.ask(PEOPLE, state="DE", city=typed)
        assert _names(result) == ["Quist", "Rusk"]
        assert {row["city"] for row in result.data["preparers"]} == {"Fort Lewiston"}
    # The city is not repeated in the street address.
    assert result.data["preparers"][0]["street_address"] == "5 Quist Lane"
    assert "Read Fort Lewistn as Fort Lewiston." in result.data["note"]
    assert _names(await desk.ask(PEOPLE, state="DE", city="Dover", name="Pine")) == ["Pine"]
    missed = await desk.ask(PEOPLE, state="DE", city="Lewess Bay")
    assert "No preparer gives an address in the city Lewess Bay." in missed.data["note"]


@pytest.mark.parametrize(
    ("counts", "ranked"),
    [
        (
            {"HAZLETON": 9, "Hazle Township": 3, "HAZLE TWP": 2},
            {"Hazleton": 9, "Hazle Township": 5},
        ),
        ({"ELLIJAY": 5, "EAST ELLIJAY": 2}, {"Ellijay": 5, "East Ellijay": 2}),
        ({"WYOMING": 13, "WEST WYOMING": 1}, {"Wyoming": 13, "West Wyoming": 1}),
        ({"MIAMI": 3, "Miami Beach": 2}, {"Miami": 3, "Miami Beach": 2}),
        ({"W HOLLYWOOD": 4, "West Hollywood": 1}, {"West Hollywood": 5}),
        ({"WDM": 4, "West Des Moines": 1}, {"West Des Moines": 5}),
        ({"CITY INDUSTRY": 3, "City of Industry": 2}, {"City Of Industry": 5}),
        ({"W HAMPTON BCH": 3, "Westhampton Beach": 2}, {"Westhampton Beach": 5}),
        ({"Springfield": 10, "Sprngfeild": 1}, {"Springfield": 11}),
    ],
)
async def test_only_spellings_of_the_same_city_are_joined(
    settings: Settings, counts: dict[str, int], ranked: dict[str, int]
) -> None:
    rows = [_row("Vale", city=city) for city, number in counts.items() for _ in range(number)]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    result = await desk.ask(AREAS, state="DE")
    assert {area["city"]: area["preparers"] for area in result.data["areas"]} == ranked


async def test_an_apartment_may_always_be_a_home(settings: Settings) -> None:
    streets = {
        "flats": ["40 Elm St Apt 2", "40 Elm Street, Apartment 9", "40 Elm St apt12"],
        "office": ["10 N Mill Road Ste 4", "10 Mill Rd, 2nd Floor", "10 MILL #300"],
        "other": ["23 Via Alba", "23 Via Bruna", "23 Via Corta"],
    }
    rows = [_row(kind, street=street) for kind, texts in streets.items() for street in texts]
    desk = Desk(settings, Site(delaware=_pack(rows)))
    result = await desk.ask(PEOPLE, state="DE")
    homes = [(row["last_name"], row["address_may_be_home"]) for row in result.data["preparers"]]
    assert homes == [("flats", True)] * 3 + [("office", False)] * 3 + [("other", True)] * 3
    assert "An address with an apartment is always marked." in result.data["note"]


async def test_filters_of_people(desk: Desk) -> None:
    async def who(**options: Any) -> list[str]:
        return _names(await desk.ask(PEOPLE, state="DE", limit=100, **options))

    assert await who(credentials=["CPA"]) == ["Abel", "Dorn"]
    assert await who(credentials="Enrolled Agent") == ["Birch", "Dorn"]
    assert await who(filing_season_program=True) == ["Fenn"]
    assert await who(website="http://www.oakmoor.example", zip="19901") == [
        "Abel",
        "Birch",
        "Cole",
        "Esker",
    ]
    assert await who(phone="+1 302 555 0100", has_credential=False) == ["Cole", "Fenn", "Pine"]
    assert "Stone" in await who(has_credential=True)  # a code added later still counts
    assert await who(has_website=True, zip="19958") == ["Dorn"]
    assert await who(has_phone=False, city="Lewes") == ["Ives"]
    assert await who(zip="19958") == ["Dorn", "Ives", "Stone", "Stone"]
    assert len(await who(zip="199")) == 20
    assert await who(min_firm_preparers=2, max_firm_preparers=2) == ["Gale", "Hart", "Jute", "Lamb"]
    assert (await who(sort="largest_firm"))[0] == "Abel"
    assert (await who(sort="smallest_firm"))[-1] == "Pine"
    assert (await who(sort="smallest_firm"))[0] == "Ives"


async def test_filters_of_firms(desk: Desk) -> None:
    async def sizes(**options: Any) -> list[int]:
        result = await desk.ask(FIRMS, state="DE", limit=100, **options)
        return [firm["preparers"] for firm in result.data["firms"]]

    assert await sizes(min_preparers=2) == [7, 2, 2]
    assert await sizes(min_preparers=2, max_preparers=6) == [2, 2]
    assert await sizes(website="oakmoor.example") == [7]
    assert await sizes(phone="3025550120") == [2]
    assert await sizes(has_website=True) == [7, 2, 1, 1]
    assert len(await sizes(has_phone=False)) == 7


async def test_an_empty_answer_says_why(desk: Desk) -> None:
    result = await desk.ask(PEOPLE, state="DE", city="Lewes", credentials=["attorney"])
    assert result.data["total"] == 0
    assert "Without the credentials filter the number of preparers is 2." in result.data["note"]
    assert "Without the city filter the number of preparers is 1." in result.data["note"]
    none = await desk.ask(FIRMS, state="DE", city="Lewes", zip="19901")
    assert "Without the zip filter the number of preparers is 2." in none.data["note"]
    wrong = await desk.ask(FIRMS, state="DE", zip="10001")
    assert "ZIP 10001 is in New York, not in this file." in wrong.data["note"]
    blank = await desk.ask(FIRMS, zip="19899")
    assert "No preparer gives an address in ZIP 19899." in blank.data["note"]
    small = await desk.ask(FIRMS, state="DE", min_preparers=50)
    assert "Without the size filter the number of firms is 12." in small.data["note"]


async def test_pages_follow_each_other(desk: Desk) -> None:
    first = await desk.ask(PEOPLE, state="DE", limit=15)
    assert (first.page.next_cursor, first.page.total) == ("15", 20)
    second = await desk.ask(PEOPLE, state="DE", limit=15, offset=15)
    assert second.page.next_cursor is None
    everyone = await desk.ask(PEOPLE, state="DE", limit=100)
    assert _names(first) + _names(second) == _names(everyone)
    past = await desk.ask(PEOPLE, state="DE", offset=50)
    assert "offset is past the last of 20 preparers." in past.data["note"]
    assert desk.site.asked == ["delaware"]


async def test_cities_and_zip_codes_are_ranked(desk: Desk) -> None:
    result = await desk.ask(AREAS, state="DE")
    top = result.data["areas"][0]
    assert top == {
        "city": "Dover",
        "state": "DE",
        "country": "US",
        "preparers": 14,
        "firms": 7,
        "firms_with_one_preparer": 4,
        "credentials": {"attorney": 1, "CPA": 1, "enrolled agent": 1},
        "with_phone": 10,
        "with_website": 7,
        "share_percent": 70.0,
        "rank": 1,
    }
    assert [area["city"] for area in result.data["areas"]] == [
        "Dover",
        "Fort Lewiston",
        "Lewes",
        "Lewes Beach",
    ]
    assert result.primitives[0].title == "Dover: 14 tax preparers"
    zips = await desk.ask(AREAS, state="DE", group_by="zip", rank_by="firms", limit=2)
    assert [(a["zip"], a["firms"], a["city"]) for a in zips.data["areas"]] == [
        ("19901", 7, "Dover"),
        ("19958", 4, "Lewes"),
    ]
    assert zips.primitives[1].metric == "tax_firms"
    held = await desk.ask(AREAS, state="DE", credentials=["CPA"], firm="Oakmoor", offset=1)
    assert [(a["rank"], a["city"], a["preparers"]) for a in held.data["areas"]] == [(2, "Lewes", 1)]
    assert held.primitives[0].title == "Lewes: 1 tax preparers with CPA"


async def test_all_states_are_compared(settings: Settings) -> None:
    islands = [_row("Teal", state="PR", held="CPA"), _row("Umber", state="VI")]
    empty = _pack([_row("Vole", state="TX", held="EA")])
    files: dict[str, Any] = {"other": None, "us-territories": _pack(islands), "texas": empty}
    desk = Desk(settings, Site(**files))
    result = await desk.ask(AREAS, group_by="state")
    rows = [(a["rank"], a["state_name"], a["preparers"]) for a in result.data["areas"]]
    assert rows == [
        (1, "Delaware", 20),
        (2, "Puerto Rico", 1),
        (3, "Texas", 1),
        (4, "U.S. Virgin Islands", 1),
    ]
    assert result.data["areas"][0]["credentials"]["CPA"] == 2
    assert "The IRS did not return the files for alabama, alaska," in result.data["note"]
    assert "Read from 3 files" in result.data["note"]
    assert result.data["file_date"] == "2026-08-14"
    assert "washington-dc" in desk.site.asked
    held = await desk.ask(AREAS, group_by="state", credentials=["CPA"])
    rows = [(a["state"], a["preparers"], a["all_preparers"]) for a in held.data["areas"]]
    assert rows == [("DE", 2, 20), ("PR", 1, 1)]
    assert held.data["areas"][0]["share_percent"] == 66.67


async def test_the_state_ranking_counts_islands_in_the_international_file(
    settings: Settings,
) -> None:
    abroad = [_row("Wren", state="99", country="PR", held="CPA") for _ in range(2)]
    abroad += [_row("Yates", state="99", country="AE"), _row("Zane", state="99", country="GU")]
    islands = _pack([_row("Teal", state="PR")])
    site = Site(other=None, international=_pack(abroad), **{"us-territories": islands})
    result = await Desk(settings, site).ask(AREAS, group_by="state")
    rows = {area["state"]: area["preparers"] for area in result.data["areas"]}
    assert rows == {"DE": 20, "PR": 3, "GU": 1}
    assert "the international file lists in Puerto Rico" in result.data["note"]


async def test_no_state_file_at_all_is_an_error(settings: Settings) -> None:
    site = Site(other=None)
    del site.files["delaware"]
    with pytest.raises(UpstreamError):
        await Desk(settings, site).ask(AREAS, group_by="state")


async def test_territories_share_one_file(settings: Settings) -> None:
    rows = [_row("Teal", state="PR", zip="00901"), _row("Umber", state="VI", zip="00801")]
    desk = Desk(settings, Site(**{"us-territories": _pack(rows)}))
    assert _names(await desk.ask(PEOPLE, state="Puerto Rico")) == ["Teal"]
    assert _names(await desk.ask(PEOPLE, zip="00801")) == ["Umber"]
    assert _names(await desk.ask(PEOPLE, zip="96799")) == []
    assert _names(await desk.ask(PEOPLE, state="US territories")) == ["Teal", "Umber"]
    assert desk.site.asked == ["us-territories"]


async def test_addresses_abroad_have_no_phone(settings: Settings) -> None:
    rows = [
        _row("Wren", state="99", country="IN", city="Bengaluru", zip="560016"),
        _row("Yates", state="ON", country="CA", city="Toronto", zip="M5V 1A1"),
    ]
    columns = [column for column in COLUMNS if column != "BUS_PHNE_NBR"]
    desk = Desk(settings, Site(international=_pack(rows, columns=columns)))
    result = await desk.ask(PEOPLE, country="India", city="Bangalore")
    row = result.data["preparers"][0]
    assert (row["last_name"], row["country"], row["state"], row["phone"]) == (
        "Wren",
        "IN",
        None,
        None,
    )
    assert "no phone numbers" in result.data["note"]
    assert _names(await desk.ask(PEOPLE, state="International")) == ["Wren", "Yates"]
    zips = await desk.ask(AREAS, state="International", group_by="zip")
    assert {area["zip"] for area in zips.data["areas"]} == {"560016", "M5V 1A1"}
    missed = await desk.ask(PEOPLE, country="Chile")
    assert "The file has no address in Chile." in missed.data["note"]


async def test_mexico_city_has_one_name(settings: Settings) -> None:
    cities = ["MEXICO CITY", "Ciudad de Mexico", "CDMX", "CDMX"]
    rows = [_row("Wren", state="99", country="MX", city=city, zip="06600") for city in cities]
    desk = Desk(settings, Site(international=_pack(rows)))
    for typed in ("Mexico City", "Ciudad de México", "cdmx"):
        assert (await desk.ask(PEOPLE, country="Mexico", city=typed)).data["total"] == 4
    result = await desk.ask(AREAS, country="Mexico")
    assert [area["city"] for area in result.data["areas"]] == ["Mexico City"]


async def test_common_ways_to_type_a_credential_or_zip_work(desk: Desk) -> None:
    for typed in ("CPAs", "C.P.A.", "CPA's", "certified public accountants"):
        assert (await desk.ask(PEOPLE, state="DE", credentials=[typed])).data["total"] == 2
    assert (await desk.ask(PEOPLE, state="DE", credentials="Enrolled Agents")).data["total"] == 2
    assert (await desk.ask(PEOPLE, zip="19958-1234")).data["total"] == 4
    with pytest.raises(ValidationError, match="ZIP 00000 is not a known US ZIP code"):
        await desk.ask(PEOPLE, zip="00000")
    with pytest.raises(ValidationError, match="Use a five-digit ZIP code"):
        await desk.ask(PEOPLE, zip="7870")


async def test_state_comes_from_city_zip_or_country(settings: Settings) -> None:
    desk = Desk(settings, Site(other=_pack(_delaware())))
    for options in (
        {"city": "Austin, TX"},
        {"zip": "78701"},
        {"zip": "787"},
        {"state": "washington dc"},
        {"zip": "20001"},
        {"state": "new york"},
        {"country": "UK"},
    ):
        await desk.ask(FIRMS, **options)
    # A fifth file makes room by dropping the ones read before.
    await desk.ask(FIRMS, state="OH")
    await desk.ask(FIRMS, state="TX")
    assert desk.site.asked == [
        "texas",
        "washington-dc",
        "new-york",
        "international",
        "ohio",
        "texas",
    ]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (PEOPLE, {}),
        (PEOPLE, {"city": "Austin"}),
        (PEOPLE, {"state": "Atlantis"}),
        (PEOPLE, {"city": "Austin, TX", "state": "OK"}),
        (PEOPLE, {"zip": "1234"}),
        (PEOPLE, {"state": "TX", "country": "India"}),
        (PEOPLE, {"country": "US"}),
        (PEOPLE, {"country": "Atlantis"}),
        (PEOPLE, {"state": "TX", "firm": "&&"}),
        (PEOPLE, {"state": "TX", "name": "--"}),
        (PEOPLE, {"state": "TX", "limit": 101}),
        (PEOPLE, {"state": "TX", "offset": 100_001}),
        (PEOPLE, {"state": "TX", "credentials": ["plumber"]}),
        (PEOPLE, {"state": "TX", "phone": "555-0100 ext"}),
        (PEOPLE, {"state": "TX", "website": "no site"}),
        (PEOPLE, {"state": "TX", "min_firm_preparers": 5, "max_firm_preparers": 2}),
        (FIRMS, {"state": "TX", "min_preparers": 5, "max_preparers": 2}),
        (FIRMS, {"state": "TX", "max_preparers": 100_001}),
        (FIRMS, {"state": "TX", "surprise": 1}),
        (AREAS, {}),
        (AREAS, {"group_by": "state", "state": "TX"}),
        (AREAS, {"group_by": "state", "rank_by": "firms"}),
    ],
)
async def test_bad_options_are_refused(
    desk: Desk, capability: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await desk.ask(capability, **options)
    assert desk.site.asked == []


@pytest.mark.parametrize(
    "content",
    [
        b"<html>not a zip</html>",
        _pack([]),
        _pack(_delaware(), columns=COLUMNS[1:]),
        None,
    ],
)
async def test_a_changed_or_missing_file_is_an_error(settings: Settings, content: Any) -> None:
    desk = Desk(settings, Site(delaware=content))
    with pytest.raises(UpstreamError):
        await desk.ask(PEOPLE, state="DE")


def test_the_descriptor_states_the_terms(desk: Desk) -> None:
    described = desk.adapter.descriptor
    assert "no license and no condition of use" in str(described.license)
    assert desk.adapter.primitive_capabilities() == {c.id for c in described.capabilities}


async def test_a_changed_state_file_is_an_error(settings: Settings) -> None:
    no_phone = [column for column in COLUMNS if column != "BUS_PHNE_NBR"]
    codes = [_row("Abel", held="LICENSE 1"), _row("Birch", held="LICENSE 2")]
    for content, message in (
        (_pack([]), "empty"),
        (_pack(_delaware(), columns=no_phone), "BUS_PHNE_NBR"),
        (_pack(codes), "LICENSE 1"),
    ):
        desk = Desk(settings, Site(delaware=content))
        for capability in (PEOPLE, FIRMS):
            with pytest.raises(UpstreamError, match=message):
                await desk.ask(capability, state="DE")


@pytest.mark.parametrize("rows", [[], [_row("Abel", held="LICENSE 1")]])
async def test_changed_files_never_count_as_no_preparers(
    settings: Settings, rows: list[dict[str, str]]
) -> None:
    desk = Desk(settings, Site(delaware=_pack(rows), other=_pack(rows)))
    with pytest.raises(UpstreamError):
        await desk.ask(AREAS, group_by="state")


async def test_people_without_credentials_are_an_empty_answer(settings: Settings) -> None:
    desk = Desk(settings, Site(delaware=_pack([_row("Abel"), _row("Birch")])))
    result = await desk.ask(PEOPLE, state="DE", credentials=["CPA"])
    assert (result.data["preparers"], result.data["total"]) == ([], 0)
