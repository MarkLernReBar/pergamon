from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import us_addresses
from pergamon.providers.us_addresses import build_adapters

MATCH, LOOKUP = "addresses.match", "coordinates.lookup"


def area(name: str, code: str, **more: Any) -> dict[str, Any]:
    return {
        "NAME": name,
        "GEOID": code,
        "BASENAME": name,
        "AREALAND": 25899881,
        "AREAWATER": 0,
        "CENTLAT": "+40.5000000",
        "CENTLON": "-074.2500000",
        "OBJECTID": 7,
        **more,
    }


def layers(**changes: Any) -> dict[str, Any]:
    """The areas around one made-up address in Ohio, in the order the publisher happens to use."""
    held = {
        "2020 Census Blocks": [area("Block 1001", "390490030001001", UR="U", LWBLKTYP="L")],
        "Unified School Districts": [
            area("Sample City School District", "3904380", LOGRADE="PK", HIGRADE="12")
        ],
        "120th Congressional Districts": [area("Congressional District 3", "3903", CDSESSN="120")],
        "2026 State Legislative Districts - Upper": [
            area("State Senate District 15", "39015", LSY="2026")
        ],
        "2026 State Legislative Districts - Lower": [
            area("State House District 1", "39001", LSY="2026")
        ],
        "Incorporated Places": [
            area("Sample city", "3918000", CBSAPCI="Y", PLACENS="01086101", POP100="")
        ],
        "Counties": [area("Example County", "39049", COUNTYNS="01074037")],
        "County Subdivisions": [area("Sample township", "3904918000")],
        "States": [area("Ohio", "39", STUSAB="OH", STATENS="01085497")],
        "Metropolitan Statistical Areas": [area("Sample, OH Metro Area", "18140", HU100="")],
        "Census Tracts": [area("Census Tract 30", "39049003000")],
        "Census Block Groups": [area("Block Group 1", "390490030001")],
        "2020 Census ZIP Code Tabulation Areas": [area("ZCTA5 43215", "43215")],
        "Urban Areas": [area("Sample, OH Urban Area", "19234")],
        "Census Regions": [area("Midwest Region", "2")],
    }
    held.update(changes)
    return {key: value for key, value in held.items() if value is not None}


def match(
    street: str = "100 N EXAMPLE AVE",
    city: str = "SAMPLE",
    state: str = "OH",
    zip_code: str = "43215",
    x: float = -83.0001234,
    y: float = 39.9601234,
    areas: dict[str, Any] | None = None,
    line: str = "555001",
    **parts: str,
) -> dict[str, Any]:
    number, *words = street.split()
    components = {
        "zip": zip_code,
        "streetName": words[1] if len(words) > 2 else words[0],
        "preType": "",
        "city": city,
        "preDirection": words[0] if len(words) > 2 else "",
        "suffixDirection": "",
        "fromAddress": number,
        "toAddress": "198",
        "state": state,
        "suffixType": words[-1],
        **parts,
    }
    middle = f"{parts['urb']}, " if "urb" in parts else ""
    return {
        "tigerLine": {"side": "R" if line else "", "tigerLineId": line},
        "geographies": areas or layers(),
        "coordinates": {"x": x, "y": y},
        "addressComponents": components,
        "matchedAddress": f"{street}, {middle}{city}, {state}, {zip_code}",
    }


class Census:
    """A stand-in for the publisher that keeps each request."""

    def __init__(self, settings, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        http = HttpGateway(settings, transport=httpx.MockTransport(self.reply), resolve_dns=False)
        self.adapter = build_adapters(settings, http)[0]

    def reply(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        second = "Second" in str(request.url)
        answer = self.answers[-1 if second else 0]
        if isinstance(answer, httpx.Response):
            return answer
        key = "geographies" if isinstance(answer, dict) else "addressMatches"
        return httpx.Response(200, json={"result": {"input": {}, key: answer}})

    async def ask(self, capability: str, **options: Any):
        return await call_adapter(self.adapter, capability, options)

    async def data(self, **options: Any) -> dict[str, Any]:
        return (await self.ask(MATCH, **options)).data

    async def differences(self, address: str) -> list[str]:
        return (await self.data(address=address))["matches"][0]["differences"]


@pytest.fixture(autouse=True)
def after_the_new_congress(monkeypatch) -> None:
    monkeypatch.setattr(us_addresses, "_today", lambda: date(2027, 1, 3))


async def test_address_gives_clean_spelling_point_and_areas(settings) -> None:
    census = Census(settings, [match()])
    result = await census.ask(MATCH, address="100 North Example Avenue, Sample, Ohio 43215-0110")
    (request,) = census.requests
    assert request.url.host == "geocoding.geo.census.gov"
    assert request.url.path == "/geocoder/geographies/onelineaddress"
    assert dict(request.url.params) == {
        "address": "100 North Example Avenue, Sample, Ohio 43215-0110",
        "benchmark": "Public_AR_Current",
        "vintage": "Current_Current",
        "layers": "all",
        "format": "json",
    }
    assert result.source_urls == [str(request.url)]
    assert result.page.total == 1
    data = result.data
    assert (data["result"], data["count"]) == ("one match", 1)
    assert "unit" not in data and "shared_areas" not in data
    row = data["matches"][0]
    assert row["address"] == "100 N EXAMPLE AVE, SAMPLE, OH, 43215"
    assert (row["street"], row["city"], row["state"], row["zip"]) == (
        "100 N EXAMPLE AVE",
        "SAMPLE",
        "OH",
        "43215",
    )
    assert (row["latitude"], row["longitude"]) == (39.960123, -83.000123)
    assert (row["match"], row["differences"], row["not_inside"]) == ("as typed", [], [])
    assert row["street_parts"] == {"direction_before": "N", "name": "EXAMPLE", "type": "AVE"}
    assert row["block"] == {
        "street_line_id": "555001",
        "side": "right",
        "first_number": "100",
        "last_number": "198",
    }
    assert "does not prove that a building" in data["note"]
    assert "Send business addresses only" in data["note"]
    assert "near match" not in data["note"] and "Congress" not in data["note"]


async def test_each_area_keeps_its_useful_facts(settings) -> None:
    areas = (await Census(settings, [match()]).data(address="100 N Example Ave, 43215"))["matches"][
        0
    ]["areas"]
    assert list(areas)[:5] == ["state", "county", "city", "county_subdivision", "metro_area"]
    assert areas["county"] == {
        "name": "Example County",
        "code": "39049",
        "land_square_miles": 10.0,
        "water_square_miles": 0.0,
        "center_latitude": 40.5,
        "center_longitude": -74.25,
        "gnis_id": "01074037",
    }
    assert areas["state"]["abbreviation"] == "OH"
    assert areas["city"]["main_city_of_metro_area"] is True
    assert areas["city"]["kind"].startswith("city, town or village")
    assert areas["metro_area"]["kind"] == "metro area"
    district = areas["congressional_district"]
    assert (district["short_name"], district["congress"]) == ("OH-3", 120)
    assert district["term"] == "January 2027 to January 2029"
    assert areas["state_senate_district"]["map_year"] == "2026"
    assert areas["state_house_district"]["name"] == "State House District 1"
    assert areas["school_districts"][0]["grades"] == "PK to 12"
    assert areas["census_block"]["urban_or_rural"] == "urban"
    assert areas["census_tract"]["code"] == "39049003000"
    assert areas["census_block_group"]["code"] == "390490030001"
    assert areas["zip_area"]["code"] == "43215"
    assert "other_areas" not in areas


async def test_missing_areas_say_why_and_rare_layers_are_kept(settings) -> None:
    held = layers(
        **{
            "Incorporated Places": None,
            "Metropolitan Statistical Areas": None,
            "Unified School Districts": None,
            "Elementary School Districts": [area("Low District", "3900001", HIGRADE="08")],
            "Secondary School Districts": [area("High District", "3900002", HIGRADE="12")],
            "Oklahoma Tribal Statistical Areas": [area("Sample OTSA", "5620R")],
            "120th Congressional Districts": [area("At Large", "3900", CDSESSN="120")],
        }
    )
    census = Census(settings, held)
    data = (await census.ask(LOOKUP, latitude=39.96, longitude=-83)).data
    assert census.requests[0].url.path == "/geocoder/geographies/coordinates"
    params = census.requests[0].url.params
    assert (float(params["x"]), float(params["y"])) == (-83, 39.96)
    assert params["layers"] == "all"
    schools = [school["name"] for school in data["areas"]["school_districts"]]
    assert schools == ["Low District", "High District"]
    assert data["areas"]["congressional_district"]["short_name"] == "OH-AL"
    other = data["areas"]["other_areas"][0]
    assert (other["type"], other["name"]) == ("Oklahoma Tribal Statistical Areas", "Sample OTSA")
    assert data["not_inside"] == [
        "No city contains the point. It is outside city limits, in the county part named Sample "
        "township.",
        "No metro or micro area contains the point.",
    ]


async def test_open_water_and_small_towns(settings) -> None:
    held = layers(
        **{
            "Incorporated Places": None,
            "Unified School Districts": None,
            "Metropolitan Statistical Areas": None,
            "Micropolitan Statistical Areas": [area("Tiny, OH Micro Area", "29999")],
            "County Subdivisions": [area("County subdivisions not defined", "3904900000")],
            "2020 Census Blocks": [area("Block 1", "390499900000003", LWBLKTYP="W")],
        }
    )
    data = (await Census(settings, held).ask(LOOKUP, latitude=41.9, longitude=-82)).data
    assert data["areas"]["metro_area"]["kind"].startswith("micro area")
    assert data["not_inside"] == [
        "The point is in open water.",
        "No city contains the point. It is outside city limits.",
        "The map has no school district at the point.",
    ]


async def test_delegate_seat_and_consolidated_city(settings) -> None:
    held = layers(
        **{
            "States": [area("District of Columbia", "11", STUSAB="DC")],
            "120th Congressional Districts": [area("Delegate District", "1198", CDSESSN="120")],
            "Consolidated Cities": [area("Sample City-Example County", "1836000")],
        }
    )
    areas = (await Census(settings, held).ask(LOOKUP, latitude=38.9, longitude=-77)).data["areas"]
    assert areas["congressional_district"]["short_name"] == "DC-AL"
    assert areas["consolidated_city"]["code"] == "1836000"
    assert "other_areas" not in areas


async def test_connecticut_keeps_the_old_county_name(settings) -> None:
    held = layers(
        **{
            "Counties": [area("Capitol Planning Region", "09110")],
            "2020 Census Blocks": [area("Block 1036", "090035021001036", UR="R")],
        }
    )
    result = await Census(settings, held).ask(LOOKUP, latitude=41.7658, longitude=-72.6734)
    assert result.data["areas"]["county"]["former_county"] == "Hartford County"
    assert result.data["areas"]["census_block"]["urban_or_rural"] == "rural"
    assert "planning regions" in result.data["note"]
    place = result.primitives[0]
    assert place.title == "Sample city, Capitol Planning Region, Ohio"
    assert (place.latitude, place.longitude, place.place_type) == (41.7658, -72.6734, "point")


async def test_districts_of_the_next_congress_are_named_until_it_starts(
    settings, monkeypatch
) -> None:
    census = Census(settings, [match()])
    monkeypatch.setattr(us_addresses, "_today", lambda: date(2027, 1, 2))
    note = (await census.data(address="100 N Example Ave, 43215"))["note"]
    assert "Congress 120, which starts on 3 January 2027" in note


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("100 n example ave sample ohio", []),
        ("100 N. Example Ave., Sample, OH, U.S.A.", []),
        ("Sample Tower, 100 N Example Ave, 5th Floor, Sample, OH", []),
        ("100 N Example Ave, PO Box 9, Sample, OH", []),
        ("100 N Example Ave, Sample", []),
        ("100 Example Ave, Sample, OH", ["The map has 100 N EXAMPLE AVE. You did not type N."]),
        (
            "100 N Example Street, Sample, OH",
            [
                "The map has 100 N EXAMPLE AVE. You did not type AVE.",
                "The match does not use ST.",
            ],
        ),
        ("100 N Example Ave, Other, OH", ["The mailing city is SAMPLE, not OTHER."]),
        (
            "100 N Example Ave, Ohio",
            ["The map chose SAMPLE, OH. You did not type that city."],
        ),
        ("100 N Example Ave, Sample, LA", ["The mailing state is OH, not LA."]),
        ("100 N Example Ave, Sample, OH 90210", ["The ZIP Code is 43215, not 90210."]),
    ],
)
async def test_each_difference_is_named(settings, typed: str, expected: list[str]) -> None:
    data = await Census(settings, [match()]).data(address=typed)
    assert data["matches"][0]["differences"] == expected
    assert data["matches"][0]["match"] == ("near" if expected else "as typed")
    assert ("This is a near match" in data["note"]) is bool(expected)


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("One Fifth Ave, New York City, NY", match("1 5TH AVE", "NEW YORK", "NY", "10003")),
        ("One Fifth Ave, NYC", match("1 5TH AVE", "NEW YORK", "NY", "10003")),
        ("9 Main Street, Saint Louis, Mo.", match("9 MAIN ST", "ST LOUIS", "MO", "63102")),
        ("9 Main St, Ft. Worth, Tex.", match("9 MAIN ST", "FORT WORTH", "TX", "76102")),
        ("9 Main St, Cañon City, Colorado", match("9 MAIN ST", "CANON CITY", "CO", "81212")),
        ("3711 Main St, Astoria, NY", match("37-11 MAIN ST", "ASTORIA", "NY", "11101")),
        ("9 Main St, Washington", match("9 MAIN ST", "WASHINGTON", "DC", "20003")),
        ("9 Main St NE, 30303", match("9 MAIN ST NE", "ATLANTA", "GA", "30303")),
        ("9 Main St\nLA, CA", match("9 MAIN ST", "LOS ANGELES", "CA", "90012")),
        ("9 Sample Alley, Boston, MA", match("9 SAMPLE ALY", "BOSTON", "MA", "02108")),
        ("9 County Road 220, Ocala, FL", match("9 CO RD 220", "OCALA", "FL", "34470")),
        ("9 CR 220, Ocala, FL", match("9 CO RD 220", "OCALA", "FL", "34470")),
        ("9 State Highway 35, Dover, NJ", match("9 STATE RTE 35", "DOVER", "NJ", "07801")),
        ("9 US-1, Ocala, FL", match("9 US HWY 1", "OCALA", "FL", "34470")),
        ("9 Main St, O'Fallon, MO", match("9 MAIN ST", "O FALLON", "MO", "63366")),
        ("9 Main St O'Fallon MO", match("9 MAIN ST", "O FALLON", "MO", "63366")),
        ("9 Main St, Coeur d'Alene, ID", match("9 MAIN ST", "COEUR D ALENE", "ID", "83814")),
        ("9 LaSalle St, Boston, MA", match("9 LA SALLE ST", "BOSTON", "MA", "02108")),
        ("9 La Salle St, Boston, MA", match("9 LASALLE ST", "BOSTON", "MA", "02108")),
        ("9 W 34 St, New York, NY", match("9 W 34TH ST", "NEW YORK", "NY", "10001")),
        ("9 Main St, Astoria, Queens, NY", match("9 MAIN ST", "ASTORIA", "NY", "11101")),
        ("9 Main St, Boston 02108, MA", match("9 MAIN ST", "BOSTON", "MA", "02108")),
        ("9 Main St, NW, Washington, DC", match("9 MAIN ST NW", "WASHINGTON", "DC", "20001")),
        ("9 Kings Ct, 30303", match("9 KINGS CT", "ATLANTA", "GA", "30303")),
        ("9 Kings Ct 06510", match("9 KINGS CT", "NEW HAVEN", "CT", "06510")),
        ("N 9 Main St, Boston, MA", match("9 N MAIN ST", "BOSTON", "MA", "02108")),
        ("9 S Main St, 46601", match("9 S MAIN ST", "SOUTH BEND", "IN", "46601")),
        ("9 South Main Street South Bend IN", match("9 S MAIN ST", "SOUTH BEND", "IN", "46601")),
        ("South Tower 9 Main St, Boston, MA", match("9 MAIN ST", "BOSTON", "MA", "02108")),
        ("350-360 Main St, Boston, MA", match("350 MAIN ST", "BOSTON", "MA", "02108")),
        ("1200-1250 Main St, Boston, MA", match("1250 MAIN ST", "BOSTON", "MA", "02108")),
    ],
)
async def test_everyday_spellings_are_not_differences(
    settings, typed: str, found: dict[str, Any]
) -> None:
    assert await Census(settings, [found]).differences(typed) == []


@pytest.mark.parametrize(
    ("typed", "found", "expected"),
    [
        *(
            (typed, match("9 MAIN ST", "KANSAS CITY", "MO", "64105"), "state is MO, not KS.")
            for typed in (
                "9 Main St, Kansas City, Kansas",
                "9 Main St Kansas City Kansas",
                "9 Main St, Kansas City, Kansas 64105",
                "9 Main St, Kansas",
            )
        ),
        (
            "9 NE Main St, Salem, NE",
            match("9 NE MAIN ST", "SALEM", "OR", "97301"),
            "state is OR, not NE.",
        ),
        (
            "9 Main St, Salem, NE",
            match("9 NE MAIN ST", "SALEM", "NE", "68433"),
            "You did not type NE.",
        ),
        *(
            (typed, match("9 S MAIN ST", "SOUTH BEND", "IN", "46601"), "You did not type S.")
            for typed in ("9 Main St, South Bend, IN 46601", "9 Main St South Bend IN")
        ),
        (
            "South Tower 9 Main St, Boston",
            match("9 S MAIN ST", "BOSTON", "MA", "02108"),
            "You did not type S.",
        ),
        (
            "9 South St, Boston, MA",
            match("9 S SOUTH ST", "BOSTON", "MA", "02108"),
            "You did not type S.",
        ),
        (
            "9 Boston, Boston, MA",
            match("9 BOSTON AVE", "BOSTON", "MA", "02108"),
            "You did not type AVE.",
        ),
        (
            "37-11 Main St, Boston, MA",
            match("11 MAIN ST", "BOSTON", "MA", "02108"),
            "You did not type 11.",
        ),
        (
            "9 Route 35, Dover, NJ",
            match("9 STATE RTE 35", "DOVER", "NJ", "07801"),
            "You did not type STATE.",
        ),
        (
            "5th Ave, New York, NY",
            match("5 NEW ST", "NEW YORK", "NY", "10005"),
            "You did not type a building number",
        ),
        (
            "Urb Villa Sample, 9 Calle 1, San Juan, PR",
            match("9 CLL 1", "SAN JUAN", "PR", "00927", urb=""),
            "You typed VILLA SAMPLE. To check it",
        ),
    ],
)
async def test_differences_are_not_hidden(settings, typed: str, found: Any, expected: str) -> None:
    assert expected in " ".join(await Census(settings, [found]).differences(typed))


async def test_two_sides_of_a_town_with_a_direction_in_its_name(settings) -> None:
    sides = [match(f"9 {side} MAIN ST", "SOUTH BEND", "IN", "46601") for side in "NS"]
    data = await Census(settings, sides).data(address="9 Main St, South Bend, IN")
    assert [row["match"] for row in data["matches"]] == ["near", "near"]


@pytest.mark.parametrize(
    ("typed", "unit"),
    [
        ("Chrysler Building 100 N Example Ave, Sample, OH", None),
        ("Sample Suites 100 N Example Ave, Sample, OH", None),
        ("Building 5, 100 N Example Ave, Sample, OH", "Building 5"),
        ("Suite 5 100 N Example Ave, Sample, OH", "Suite 5"),
        ("100 N Example Ave Building 5, Sample, OH", "Building 5"),
        ("100 N Example Ave FL 33, Sample OH", "FL 33"),
        ("100 N Example Ave Suite A-1, Sample, OH", "Suite A-1"),
        ("100 N Example Ave Suite B-200, Sample, OH", "Suite B-200"),
        ("100 N Example Ave Stes 100 & 200, Sample, OH", "Stes 100 & 200"),
        ("100 N Example Ave Suites 3300-3310, Sample, OH", "Suites 3300-3310"),
        ("100 N Example Ave Bsmt, Sample, OH", "Bsmt"),
        ("100 N Example Ave Second Floor, Sample, OH", "Second Floor"),
        ("100 N Example Ave Suite No. 7, Sample, OH", "Suite No. 7"),
    ],
)
async def test_units_are_read_in_full(settings, typed: str, unit: str | None) -> None:
    data = await Census(settings, [match()]).data(address=typed)
    assert (data.get("unit"), data["matches"][0]["differences"]) == (unit, [])


async def test_words_that_only_look_like_a_unit(settings) -> None:
    florida = match("9 MAIN ST", "MIAMI", "FL", "33131")
    data = await Census(settings, [florida]).data(address="9 Main St Miami FL 33131")
    assert "unit" not in data and data["matches"][0]["differences"] == []
    florida = match("9 SW 8TH ST", "MIAMI", "FL", "33130")
    assert "unit" not in await Census(settings, [florida]).data(address="9 SW 8th FL 33130")
    michigan = match("9 MAIN ST", "SAULT STE MARIE", "MI", "49783")
    data = await Census(settings, [michigan]).data(address="9 Main St, Sault Ste Marie, MI")
    assert "unit" not in data and data["matches"][0]["differences"] == []


async def test_a_range_of_numbers_is_explained(settings) -> None:
    census = Census(settings, [match()])
    assert "one end of it" in (await census.data(address="100-110 N Example Ave, 43215"))["note"]
    queens = Census(settings, [match("37-11 MAIN ST", "ASTORIA", "NY", "11101")])
    assert "one end" not in (await queens.data(address="37-11 Main St, 11101"))["note"]


async def test_city_short_names_are_sent_in_full(settings) -> None:
    census = Census(settings, [])
    await census.data(address="9 Main St\nLA, CA")
    await census.data(street="9 Main St", city="sf", state="California")
    await census.data(address="9 Main St, La Jolla, CA")
    sent = [request.url.params for request in census.requests]
    assert sent[0]["address"] == "9 Main St, Los Angeles, CA"
    assert (sent[1]["city"], sent[1]["state"]) == ("San Francisco", "CA")
    assert sent[2]["address"] == "9 Main St, La Jolla, CA"


async def test_street_fields_use_the_parsed_search(settings) -> None:
    census = Census(settings, [match("9 MAIN ST", "BOSTON", "MA", "02108")])
    data = await census.data(street="9 Main St, Suite 4", zip=2108)
    params = census.requests[0].url.params
    assert census.requests[0].url.path == "/geocoder/geographies/address"
    assert (params["street"], params["zip"]) == ("9 Main St, Suite 4", "02108")
    assert not params.get("city") and "state" not in params
    assert (data["typed"], data["unit"]) == ("9 Main St, Suite 4, 02108", "Suite 4")
    assert data["matches"][0]["match"] == "as typed"


async def test_puerto_rico_urbanization(settings) -> None:
    found = match("1 CLL 1", "SAN JUAN", "PR", "00927", urb="VILLA SAMPLE")
    census = Census(settings, [found])
    data = await census.data(street="1 Calle 1", urbanization="Villa Sample", city="San Juan")
    params = census.requests[0].url.params
    assert census.requests[0].url.path == "/geocoder/geographies/addressPR"
    assert (params["urb"], params["municipio"], params["state"]) == (
        "Villa Sample",
        "San Juan",
        "PR",
    )
    row = data["matches"][0]
    assert (row["urbanization"], row["differences"]) == ("VILLA SAMPLE", [])


async def test_another_urbanization_is_a_near_match(settings) -> None:
    found = [
        match("1 CLL 1", "SAN JUAN", "PR", "00927", urb=urb) for urb in ("URB OTHER GDN", "HILLS")
    ]
    asked = {"street": "1 Calle 1", "urbanization": "Villa Sample", "city": "San Juan"}
    data = await Census(settings, found).data(**asked)
    assert [row["differences"] for row in data["matches"]] == [
        ["The urbanization is URB OTHER GDN, not VILLA SAMPLE."],
        ["The urbanization is HILLS, not VILLA SAMPLE."],
    ]
    assert "1 CLL 1 URB OTHER GDN SAN JUAN PR 00927" in data["note"]
    assert "add the urbanization." in data["note"]
    for row, typed in zip(found, ("Other Gardens", "Urb. Hills"), strict=True):
        data = await Census(settings, [row]).data(**{**asked, "urbanization": typed})
        assert data["matches"][0]["match"] == "as typed"


async def test_tie_lists_every_place_and_what_they_share(settings) -> None:
    west = layers(
        Counties=[area("Example County", "39049")],
        **{"Census Tracts": [area("Census Tract 31", "39049003100")]},
    )
    census = Census(
        settings,
        [
            match("100 E EXAMPLE AVE", zip_code="43201"),
            match("100 EXAMPLE AVE", areas=west),
            match("100 W EXAMPLE AVE", zip_code="43201"),
        ],
    )
    result = await census.ask(MATCH, address="100 Example Ave, Sample, OH")
    data = result.data
    assert (data["result"], data["count"], result.page.total) == ("several matches", 3, 3)
    # The one without differences comes first.
    assert [row["street"] for row in data["matches"]] == [
        "100 EXAMPLE AVE",
        "100 E EXAMPLE AVE",
        "100 W EXAMPLE AVE",
    ]
    assert "3 places fit, so none is chosen" in data["note"]
    assert "add a direction such as N or the ZIP Code." in data["note"]
    assert data["shared_areas"]["county"] == "Example County"
    assert "census_tract" not in data["shared_areas"]
    assert len(result.primitives) == 3


async def test_tie_names_the_state_and_leaves_out_missing_areas(settings) -> None:
    held = layers(**{"Metropolitan Statistical Areas": None})
    found = [
        match(state=state, zip_code=zip_code, areas=held)
        for state, zip_code in (("OH", "43215"), ("OR", "97301"))
    ]
    data = await Census(settings, found).data(address="100 N Example Ave, Sample")
    assert "100 N EXAMPLE AVE SAMPLE OR 97301" in data["note"]
    assert "add the state or the ZIP Code." in data["note"]
    assert "metro_area" not in data["shared_areas"]


async def test_long_tie_is_shortened_in_the_note(settings) -> None:
    found = [match(zip_code=f"432{number}") for number in range(10, 22)]
    data = await Census(settings, found).data(address="100 N Example Ave, Sample")
    assert "12 places fit" in data["note"] and "43219 and 2 more." in data["note"]


async def test_a_list_cut_by_the_publisher_says_so(settings) -> None:
    found = [match(city=f"TOWN {number}") for number in range(50)]
    census = Census(settings, found)
    result = await census.ask(MATCH, address="100 N Example Ave, OH")
    # The places are asked for first, because the areas of 50 places are slow.
    assert [request.url.path for request in census.requests] == [
        "/geocoder/locations/onelineaddress"
    ]
    data = result.data
    assert result.page.total is None
    assert data["more_matches"] is True and "shared_areas" not in data
    assert "at most 50 matches" in data["note"] and "more places fit" in data["note"]
    assert "places fit, so none" not in data["note"] and "Areas are left out" in data["note"]
    assert "areas" not in data["matches"][0] and result.primitives[0].summary is None
    # With a town the areas are read at once, and the list can still be cut.
    census = Census(settings, found)
    result = await census.ask(MATCH, address="100 N Example Ave, Town, OH")
    assert "/geographies/" in census.requests[0].url.path and len(census.requests) == 1
    assert result.page.total is None and "shared_areas" not in result.data
    assert "Areas are left out" not in result.data["note"]


async def test_an_address_without_a_town_still_gets_its_areas(settings) -> None:
    census = Census(settings, [match()])
    result = await census.ask(MATCH, address="100 N Example Ave, OH")
    assert [request.url.path.split("/")[2] for request in census.requests] == [
        "locations",
        "geographies",
    ]
    assert result.data["matches"][0]["areas"]["county"]["name"] == "Example County"
    # A slow answer needs nine seconds, and one that never comes must not hold the first call.
    limit = census.requests[0].extensions["timeout"]["read"]
    assert 10 <= limit < 15


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        ("PO Box 1000, Sample, OH 43215", "PO box or rural route box is not a place"),
        ("P.O. Box 5, Sample, OH", "PO box or rural route box is not a place"),
        ("RR 2 Box 100, Sample, OH", "PO box or rural route box is not a place"),
        ("5th Ave, Sample, OH", "needs a building number"),
        ("100 Example Ave", "Add the city and state or the ZIP Code"),
        ("100 Example Ave, Sample, OH", "a new building, a campus or private road"),
        ("100 Example Ave, PO Box 5, Sample, OH", "a new building, a campus or private road"),
    ],
)
async def test_no_match_says_why(settings, typed: str, why: str) -> None:
    result = await Census(settings, []).ask(MATCH, address=typed)
    assert (result.data["result"], result.data["matches"], result.primitives) == (
        "no match",
        [],
        [],
    )
    assert result.data["note"].startswith("No match") and why in result.data["note"]
    assert "A match means" not in result.data["note"]


async def compared(settings, first: Any, second: Any, typed: str = "100 Second St, 43215"):
    census = Census(settings, first, second)
    result = await census.ask(MATCH, address="100 N Example Ave Ste 1, 43215", compare_with=typed)
    assert len(census.requests) == len(result.source_urls) == 2
    # The count is for the first address and the records are for both.
    assert result.page.total == len(first)
    assert len(result.primitives) == len(first) + len(second)
    return result.data["comparison"], result.data


async def test_same_place_in_two_spellings(settings) -> None:
    verdict, data = await compared(
        settings, [match()], [match()], "Second Tower, 100 N Example Ave Suite 2, 43215"
    )
    assert verdict["verdict"] == "same address"
    assert verdict["miles_apart"] == 0
    assert data["compared_address"]["count"] == 1
    assert data["count"] == 1
    assert "suites differ" in verdict["reason"]


@pytest.mark.parametrize(
    ("unit", "other", "expected"),
    [
        ("Suite 3300", "Ste. 3300", ""),
        ("Suite 3300", "#3300", ""),
        ("Suite A-1", "Ste A1", ""),
        ("33rd Floor", "Floor 33", ""),
        ("Third Floor", "FL 3", ""),
        ("Suites 100 and 200", "Stes 100 & 200", ""),
        ("Suite 3300", "", "leaves out"),
        ("Building 2 Suite 5", "Suite 5", "leaves out"),
        ("Suite 5", "Suite 6", "suites differ"),
        ("Suite 5", "Building 5", "suites differ"),
    ],
)
async def test_units_are_compared_by_their_code(settings, unit, other, expected) -> None:
    street = "100 N Example Ave"
    data = await Census(settings, [match()]).data(
        address=f"{street} {unit}, 43215", compare_with=f"{street} {other}, 43215"
    )
    verdict = data["comparison"]
    assert verdict["verdict"] == "same address"
    said = [words for words in ("leaves out", "suites differ") if words in verdict["reason"]]
    assert said == ([expected] if expected else [])


async def test_wrong_state_is_only_probably_the_same_address(settings) -> None:
    data = await Census(settings, [match("9 MAIN ST", "KANSAS CITY", "MO", "64105")]).data(
        address="9 Main St, Kansas City, Kansas", compare_with="9 Main St, Kansas City, MO"
    )
    assert data["comparison"]["verdict"] == "probably same address"


async def test_same_street_a_few_miles_away_is_another_address(settings) -> None:
    far = match(zip_code="43299", y=40.0325)
    verdict, _ = await compared(settings, [match()], [far], "Second Hall, 100 N Example Ave 43299")
    assert verdict["miles_apart"] == pytest.approx(5, abs=0.1)
    assert verdict["verdict"] == "different addresses"


async def test_different_places(settings) -> None:
    far = match("100 SECOND ST", x=-83.0001234, y=40.9601234)
    verdict, _ = await compared(settings, [match()], [far])
    assert verdict["verdict"] == "different addresses"
    assert verdict["miles_apart"] == pytest.approx(69.09, abs=0.1)
    assert "close" not in verdict["reason"]
    near = match("100 SECOND ST", y=39.9605)
    verdict, _ = await compared(settings, [match()], [near], "100 2nd St, Second City, OH")
    assert verdict["verdict"] == "probably different addresses"
    assert "near match" in verdict["reason"] and "They are close" in verdict["reason"]
    # The same street line in another town is another place.
    twin = match(y=40.9601234)
    verdict, _ = await compared(settings, [match()], [twin], "Second Hall, 100 N Example Ave 43215")
    assert verdict["verdict"] == "different addresses"


async def test_comparison_cannot_tell_without_one_match_each(settings) -> None:
    verdict, data = await compared(settings, [match()], [], "PO Box 5, Second City, OH")
    assert verdict == {"verdict": "cannot tell", "reason": "The second address has no match."}
    assert "About the second address: No match. A PO box" in data["note"]
    verdict, data = await compared(settings, [match(), match("100 S EXAMPLE AVE")], [match()])
    assert data["result"] == "several matches"
    assert verdict["reason"] == "The first address matches several places."


async def test_corner_and_apartment_are_labeled(settings) -> None:
    corner = match("5TH AVE & W 9TH ST", line="")
    data = await Census(settings, [corner]).data(address="5th Ave and W 9th St, Sample, OH")
    row = data["matches"][0]
    assert row["street_corner"] is True and "block" not in row
    assert row["differences"] == []
    assert "street corner, not a building" in data["note"]
    data = await Census(settings, [match()]).data(address="100 N Example Ave Apt 4, Sample, OH")
    assert data["unit"] == "Apt 4"
    assert "may be a person's home" in data["note"]


async def test_place_record(settings) -> None:
    result = await Census(settings, [match()]).ask(MATCH, address="100 Example Ave, 43215")
    place = result.primitives[0]
    assert place.address == place.title == "100 N EXAMPLE AVE, SAMPLE, OH, 43215"
    assert (place.kind, place.place_type, place.labels) == ("place", "address", ["near"])
    assert place.identifiers["county_code"] == "39049"
    assert place.identifiers["metro_area_code"] == "18140"
    assert place.attributes["county"] == "Example County"
    assert place.attributes["school_districts"] == ["Sample City School District"]
    assert place.summary == (
        "In Example County, Sample city, Sample, OH Metro Area, Congressional District 3"
    )


@pytest.mark.parametrize(
    ("latitude", "longitude", "hint"),
    [
        (-73.98, 40.7, "look swapped"),
        (40.7, 73.98, "missing minus sign"),
        (51.5, -0.12, "not other countries"),
    ],
)
async def test_point_outside_the_map(settings, latitude, longitude, hint) -> None:
    result = await Census(settings, {}).ask(LOOKUP, latitude=latitude, longitude=longitude)
    assert (result.data["areas"], result.data["count"], result.primitives) == ({}, 0, [])
    assert result.page.total == 0
    assert hint in result.data["note"] and "No area holds this point" in result.data["note"]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({}, "Give either address"),
        ({"address": "1 Main St, 43215", "street": "1 Main St", "zip": "43215"}, "Give either"),
        ({"address": "1 Main St", "city": "Sample"}, "whole address in address"),
        ({"street": "1 Main St", "city": "Sample"}, "street needs zip"),
        ({"street": "1 Main St", "city": "Sample", "state": "ZZ"}, "Use a US state"),
        ({"street": "1 Main St", "zip": "123"}, "Use a ZIP Code"),
        ({"street": "1 Calle 1", "urbanization": "Villa Sample"}, "Puerto Rico"),
        ({"address": "1 Main St, " + "x" * 100}, "at most 100"),
        ({"address": "1 Main St, 43215", "compare_with": "y" * 101}, "at most 100"),
        ({"address": "1 Main St, 43215", "file": "list.csv"}, "Extra inputs"),
    ],
)
async def test_unclear_requests_are_refused(settings, options, message: str) -> None:
    census = Census(settings, [])
    with pytest.raises(ValidationError, match=message):
        await census.data(**options)
    assert not census.requests


@pytest.mark.parametrize("point", [(91, 0), (0, 181), (float("nan"), 0)])
async def test_coordinates_have_limits(settings, point) -> None:
    with pytest.raises(ValidationError):
        await Census(settings, {}).ask(LOOKUP, latitude=point[0], longitude=point[1])


async def test_publisher_errors_are_passed_on(settings) -> None:
    refused = httpx.Response(400, json={"errors": ["Address cannot be empty"], "status": "400"})
    with pytest.raises(UpstreamRejected, match="Address cannot be empty"):
        await Census(settings, refused).data(address="1 Main St, 43215")
    with pytest.raises(UpstreamError):
        await Census(settings, httpx.Response(200, json=[])).data(address="1 Main St, 43215")
    page = "<html><head><title>Request Rejected</title></head></html>"
    with pytest.raises(UpstreamRejected, match="refused this text"):
        await Census(settings, httpx.Response(200, text=page)).data(address="<b>1 Main St, 43215")
    broken = match()
    del broken["coordinates"]
    with pytest.raises(UpstreamError, match="has no 'coordinates'"):
        await Census(settings, [broken]).data(address="1 Main St, 43215")


def test_descriptor(settings) -> None:
    described = Census(settings, []).adapter.descriptor
    assert [item.id for item in described.capabilities] == [MATCH, LOOKUP]
    assert "cited as the source" in described.license
    assert "Census Bureau" in described.attribution
    assert "business addresses only" in described.description
