from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.hotel_operators import HotelOperatorsAdapter

RUNS = ["2026-12-12-13-00-00", "2026-12-05-13-00-00", "2026-11-28-13-00-00", "2026-11-21-13-00-00"]


def hotel(number: int, email: str | None = None, **tags: Any) -> dict[str, Any]:
    known = {
        "brand": "Courtyard",
        "name": f"Hotel {number}",
        "addr:street_address": f"{number} Main St",
        "addr:city": "Springfield",
        "addr:state": "OH",
        "addr:postcode": "45501",
        "addr:country": "US",
        "phone": "+1 555-010-0000",
        "website": f"https://hotels.example.com/{number}",
        "capacity:rooms": 0,
    }
    names = {"state": "addr:state", "country": "addr:country", "rooms": "capacity:rooms"}
    known |= {names.get(key, key): value for key, value in tags.items()}
    if email:
        known["email"] = email
    point = {"type": "Point", "coordinates": [-83.8, 39.9]}
    return {"type": "Feature", "id": f"id-{number}", "properties": known, "geometry": point}


def file(rows: list[dict[str, Any]], *, whole: bool = True) -> bytes:
    head = (
        '{"type":"FeatureCollection","dataset_attributes":{"@spider":"x",'
        '"spider:collection_time":"2026-12-13T01:02:03"},"features":['
    )
    text = "\n".join([head, ",\n".join(json.dumps(row) for row in rows)])
    return (text + "\n]}\n" if whole else text[:-40]).encode()


MARRIOTT = [
    hotel(1, "jane.roe@maplehotels.com", rooms=100),
    hotel(2, "gm@MapleHotels.com", rooms=120),
    hotel(3, "sales@mail.maplehotels.com", state="TX", brand="Aloft"),
    hotel(4, "a@oakmgmt.com", rooms=80),
    hotel(5, "b@oakmgmt.com", rooms=90),
    hotel(6, "jane.roe@gmail.com"),
    hotel(7, "c@marriott.com"),
    hotel(8, "d@sheratonspringfield.com"),
    hotel(9),
    hotel(10, "e@maplehotels.com", country="CA", state="ON"),
]
IHG = [
    hotel(21, "f@maplehotels.com", brand="Holiday Inn Express"),
    hotel(22, "g@maplepartners.com", brand="Holiday Inn"),
    hotel(23, "h@birchlodging.com", brand="Holiday Inn"),
    hotel(24, "i@hiexspringfield.com", brand="Holiday Inn Express"),
]
SONESTA = [hotel(31, "j@yahoo.com"), hotel(32, "k@birchlodging.com")]


class Publisher:
    """Serves parts of files as the real host does. ``files`` maps run and crawler to bytes."""

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], bytes] = {}
        for run in RUNS:
            self.files[run, "marriott_hotels"] = file(MARRIOTT)
            self.files[run, "ihg_hotels"] = file(IHG)
            self.files[run, "sonesta"] = file(SONESTA)
        self.whole_reads: list[str] = []
        # What the list of results says, where it differs from the file.
        self.counted: dict[tuple[str, str], int] = {}
        self.history: Any = [{"run_id": run} for run in reversed(RUNS)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/runs/history.json":
            return httpx.Response(200, json=self.history)
        if results := re.fullmatch(r"/runs/([\d-]+)/stats/_results\.json", request.url.path):
            rows = [
                {
                    "spider": crawler,
                    "filename": f"locations/spiders/{crawler}.py",
                    "features": self.counted.get((run, crawler), content.count(b'"Feature"')),
                }
                for (run, crawler), content in self.files.items()
                if run == results[1]
            ]
            return httpx.Response(200, json={"count": len(rows), "results": rows})
        found = re.fullmatch(r"/runs/([\d-]+)/output/(\w+)\.geojson", request.url.path)
        assert found
        content = self.files.get((found[1], found[2]))
        if content is None:
            return httpx.Response(404, text="Object not found")
        part = request.headers.get("range")
        if not part:
            self.whole_reads.append(f"{found[1][:10]} {found[2]}")
        if not part or not content:
            return httpx.Response(200, content=content)
        start, end = part.removeprefix("bytes=").split("-")
        piece = content[: int(end) + 1] if start else content[-int(end) :]
        headers = {"content-range": f"bytes 0-0/{len(content)}"}
        return httpx.Response(206, content=piece, headers=headers)


@pytest.fixture
def publisher() -> Publisher:
    return Publisher()


@pytest.fixture
async def adapter(settings: Settings, publisher: Publisher):
    http = HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)
    yield HotelOperatorsAdapter(http)
    await http.close()


async def test_operators_are_counted_by_the_company_part_of_the_email(adapter, publisher) -> None:
    result = await call_adapter(adapter, "operators.search", {})
    rows = result.data["operators"]
    assert [(row["operator_domain"], row["hotels"]) for row in rows] == [
        ("maplehotels.com", 4),
        ("birchlodging.com", 2),
        ("oakmgmt.com", 2),
    ]
    assert rows[0]["chains"] == {"Marriott": 3, "IHG": 1}
    assert rows[0]["brands"] == {"Courtyard": 2, "Aloft": 1, "Holiday Inn Express": 1}
    assert rows[0]["states"] == {"OH": 3, "TX": 1}
    assert "floor" in " ".join(result.data["notes"])
    assert "Hilton" in result.data["chains_without_hotel_emails"]
    assert result.primitives[0].identifiers == {"domain": "maplehotels.com"}
    assert result.source_urls[0].endswith(f"/{RUNS[0]}/output/marriott_hotels.geojson")
    assert len(publisher.whole_reads) == 3
    await call_adapter(adapter, "operators.search", {"limit": 1})
    assert len(publisher.whole_reads) == 3


async def test_a_partial_room_total_is_null_with_a_reason(adapter) -> None:
    rows = (await call_adapter(adapter, "operators.search", {})).data["operators"]
    maple, _, oak = rows
    assert maple["rooms"] is None
    assert maple["rooms_reason"] == "Rooms are published for 2 of 4 hotels."
    assert (maple["hotels_with_rooms"], maple["rooms_at_those_hotels"]) == (2, 220)
    assert (oak["rooms"], oak["rooms_reason"]) == (170, None)


async def test_nothing_before_the_at_sign_is_returned(adapter) -> None:
    for capability, options in (
        ("operators.search", {"min_hotels": 1}),
        ("operators.hotels", {"operator": "jane.roe@maplehotels.com"}),
        ("chains.coverage", {}),
    ):
        text = (await call_adapter(adapter, capability, options)).model_dump_json()
        assert "@" not in text
        assert "jane" not in text


async def test_x1_a_page_on_another_site_is_no_website_of_a_hotel(adapter, publisher) -> None:
    page = "https://www.facebook.com/exampleinn"
    publisher.files[RUNS[0], "sonesta"] = file(
        [hotel(31, "k@birchlodging.com", website=page), hotel(32, "k@birchlodging.com")]
    )
    result = await call_adapter(adapter, "operators.hotels", {"operator": "birchlodging.com"})
    rows = {row["name"]: (row["website"], row["web_page"]) for row in result.data["hotels"]}
    assert rows["Hotel 31"] == (None, page)
    assert rows["Hotel 32"] == ("https://hotels.example.com/32", None)
    places = {item.title: item for item in result.primitives if item.kind == "place"}
    assert places["Hotel 31"].url == page
    assert places["Hotel 31"].attributes["web_page"] == page


async def test_coverage_counts_what_was_left_out(adapter) -> None:
    marriott = (await call_adapter(adapter, "operators.search", {})).data["coverage"][0]
    assert marriott["hotels"] == 9
    assert marriott["with_email"] == 8
    assert marriott["with_domain_of_several_hotels"] == 5
    assert marriott["with_domain_of_one_hotel"] == 0
    assert marriott["with_webmail"] == 1
    assert marriott["with_brand_address"] == 2
    assert marriott["with_rooms"] == 4
    assert marriott["crawl_date"] == "2026-12-12"
    assert marriott["hotel_list_read_at"] == "2026-12-13T01:02:03"


async def test_filters_keep_the_size_of_the_operator(adapter) -> None:
    options = {"state": "Texas", "min_hotels": 4}
    row = (await call_adapter(adapter, "operators.search", options)).data["operators"]
    assert [(r["operator_domain"], r["hotels"], r["hotels_in_country"]) for r in row] == [
        ("maplehotels.com", 1, 4)
    ]
    found = await call_adapter(adapter, "operators.search", {"max_hotels": 2, "chain": "Sonesta"})
    assert [r["operator_domain"] for r in found.data["operators"]] == ["birchlodging.com"]
    found = await call_adapter(adapter, "operators.search", {"brand": "holiday inn"})
    assert [r["operator_domain"] for r in found.data["operators"]] == ["birchlodging.com"]
    with pytest.raises(InvalidOptions, match="Courtyard"):
        await call_adapter(adapter, "operators.search", {"brand": "Nowhere Inn"})


async def test_pages(adapter) -> None:
    first = await call_adapter(adapter, "operators.search", {"limit": 2})
    assert (first.page.total, first.page.next_cursor) == (3, "2")
    last = await call_adapter(adapter, "operators.search", {"limit": 2, "offset": 2})
    assert [r["operator_domain"] for r in last.data["operators"]] == ["oakmgmt.com"]
    assert last.page.next_cursor is None


async def test_hotels_of_one_operator_by_web_address(adapter) -> None:
    options = {"operator": "https://www.maplehotels.com/about"}
    result = await call_adapter(adapter, "operators.hotels", options)
    assert result.data["asked"] == "maplehotels.com"
    assert result.data["operators"][0]["match"] == "exact web address"
    assert [row["name"] for row in result.data["hotels"]] == [
        "Hotel 1", "Hotel 2", "Hotel 21", "Hotel 3",
    ]  # fmt: skip
    first = result.data["hotels"][0]
    assert (first["rooms"], first["street"], first["crawl_date"]) == (
        100,
        "1 Main St",
        "2026-12-12",
    )
    assert result.data["hotels"][2]["rooms"] is None
    canada = await call_adapter(adapter, "operators.hotels", {**options, "country": "CA"})
    assert canada.data["hotels_found"] == 1


async def test_a_name_gives_candidates(adapter) -> None:
    result = await call_adapter(adapter, "operators.hotels", {"operator": "Maple Hospitality LLC"})
    assert [row["operator_domain"] for row in result.data["operators"]] == [
        "maplehotels.com",
        "maplepartners.com",
    ]
    assert "candidate" in result.data["notes"][0]
    assert result.data["hotels_found"] == 5
    result = await call_adapter(adapter, "operators.hotels", {"operator": "Oak", "state": "TX"})
    assert result.data["operators"] == []
    assert "none that fits" in result.data["notes"][0]


async def test_no_match_is_not_proof_of_no_hotels(adapter) -> None:
    result = await call_adapter(adapter, "operators.hotels", {"operator": "Willow Lodging"})
    assert result.data["hotels"] == []
    assert "does not show that the company runs no hotels" in result.data["notes"][0]


@pytest.mark.parametrize(
    ("operator", "said"),
    [("gmail.com", "webmail"), ("marriott.com", "brand"), ("Hotel Group", "one company")],
)
async def test_an_address_that_shows_no_operator_is_refused(adapter, operator, said) -> None:
    with pytest.raises(InvalidOptions, match=said):
        await call_adapter(adapter, "operators.hotels", {"operator": operator})


async def test_a_crawl_that_was_cut_short_is_passed_over(adapter, publisher) -> None:
    publisher.files[RUNS[0], "marriott_hotels"] = file(MARRIOTT, whole=False)
    publisher.files[RUNS[0], "ihg_hotels"] = file(IHG[:1])
    publisher.files[RUNS[0], "sonesta"] = b""
    del publisher.files[RUNS[1], "sonesta"]
    result = await call_adapter(adapter, "operators.search", {})
    # Only the end of the first file shows that it was cut.
    assert sorted(publisher.whole_reads) == [
        "2026-11-28 sonesta",
        "2026-12-05 ihg_hotels",
        "2026-12-05 marriott_hotels",
        "2026-12-12 marriott_hotels",
    ]
    assert [one["crawl_date"] for one in result.data["coverage"]] == [
        "2026-12-05",
        "2026-12-05",
        "2026-11-28",
    ]


async def test_states_a_crawler_lost_come_from_its_last_good_crawl(adapter, publisher) -> None:
    old = "2026-08-01-13-00-00"
    texas = [hotel(100 + n, "a@oakmgmt.com", state="TX") for n in range(30)]
    ohio = [hotel(200 + n, "b@oakmgmt.com") for n in range(20)]
    weeks = [f"2026-{month}-13-00-00" for month in ("11-14", "11-07", "10-31", "10-24", "10-17")]
    publisher.history += [{"run_id": run} for run in (*weeks, old, "2026-01-03-13-00-00")]
    for run in (*RUNS, *weeks):
        publisher.files[run, "ihg_hotels"] = file(IHG)
        publisher.files[run, "sonesta"] = file(ohio)
    publisher.files[old, "sonesta"] = file([*ohio[:10], *texas, hotel(300, state="OH")])
    result = await call_adapter(adapter, "operators.hotels", {"operator": "oakmgmt.com"})
    # A hotel that left a state the new crawl read well is gone.
    assert result.data["hotels_found"] == 2 + 20 + 30
    dates = {row["state"]: row["crawl_date"] for row in result.data["hotels"][5:]}
    assert dates["TX"] == "2026-08-01"
    assert any("30 come from the crawl of 2026-08-01" in note for note in result.data["notes"])
    assert sum(old in url for url in result.source_urls) == 1


async def test_a_missing_or_short_chain_is_named(adapter, publisher) -> None:
    for run in RUNS:
        del publisher.files[run, "sonesta"]
        publisher.files[run, "ihg_hotels"] = file(IHG, whole=False)
    result = await call_adapter(adapter, "operators.search", {})
    notes = " ".join(result.data["notes"])
    assert "No crawl of Sonesta" in notes
    assert "The IHG file of 2026-12-12 stops early" in notes
    assert result.data["coverage"][2]["hotels"] is None


async def test_coverage_checks_the_silent_chains(adapter, publisher) -> None:
    for run in RUNS:
        publisher.files[run, "hilton"] = file([hotel(n) for n in range(30)])
        publisher.files[run, "hyatt"] = file([hotel(n, "x@y.com") for n in range(30)])
    publisher.files[RUNS[0], "hilton"] = file([hotel(1)])
    result = await call_adapter(adapter, "chains.coverage", {})
    checked = {row["chain"]: row for row in result.data["chains_checked"]}
    assert checked["Hilton"]["publishes_hotel_emails"] is False
    assert checked["Hilton"]["crawl_date"] == "2026-12-05"
    assert checked["Hyatt"]["with_email"] == 30
    assert checked["Wyndham"]["publishes_hotel_emails"] is None
    assert "Hyatt now publishes hotel emails" in " ".join(result.data["notes"])


BLOCK_PAGE = b"<!DOCTYPE html><html><body>You have been blocked</body></html>"
RENAMED = [{**row, "properties": {"contact": 1, "name": "x"}} for row in MARRIOTT]
NO_EMAIL = [hotel(number) for number in range(30)]


@pytest.mark.parametrize(
    "content",
    [
        BLOCK_PAGE,
        b"{}",
        file(RENAMED),
        file(NO_EMAIL),
        file([{"type": "Feature", "id": "1"}]),
        file(MARRIOTT).replace(b'"brand"', b"brand", 1),
    ],
    ids=["block page", "empty object", "renamed columns", "no email", "no properties", "bad line"],
)
async def test_an_unreadable_file_is_never_an_empty_answer(adapter, publisher, content) -> None:
    for name in publisher.files:
        publisher.files[name] = content
    for capability, options in (
        ("operators.search", {}),
        ("operators.hotels", {"operator": "maplehotels.com"}),
        ("chains.coverage", {}),
    ):
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, capability, options)


@pytest.mark.parametrize("history", [{}, [], [{"id": 1}], ["x"]])
async def test_an_unreadable_list_of_runs_raises(adapter, publisher, history) -> None:
    publisher.history = history
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "operators.search", {})


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("operators.search", {"state": "Atlantis"}),
        ("operators.search", {"chain": "Hilton"}),
        ("operators.search", {"min_hotels": 9, "max_hotels": 3}),
        ("operators.search", {"country": "Nowhere"}),
        ("operators.hotels", {}),
        ("operators.hotels", {"operator": "--"}),
        ("chains.coverage", {"chain": "IHG"}),
    ],
)
async def test_invalid_options(adapter, capability, options) -> None:
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)


async def test_two_hotels_at_one_place_are_one_site(adapter) -> None:
    rows = (await call_adapter(adapter, "operators.search", {})).data["operators"]
    assert {row["sites"] for row in rows} == {1}


@pytest.mark.parametrize("domain", ["gmai.com", "midconetwork.com", "mariott.com"])
async def test_misspelt_mail_and_brand_names_are_not_operators(
    adapter, publisher, domain: str
) -> None:
    rows = [hotel(41, f"a@{domain}"), hotel(42, f"b@{domain}")]
    publisher.files[RUNS[0], "sonesta"] = file(rows)
    found = (await call_adapter(adapter, "operators.search", {})).data["operators"]
    assert domain not in [row["operator_domain"] for row in found]


async def test_a_country_without_hotels_says_so(adapter) -> None:
    data = (await call_adapter(adapter, "operators.search", {"country": "ZZ"})).data
    assert data["operators"] == []
    assert "ZZ" in " ".join(data["notes"])


async def test_a_maximum_says_that_it_works_on_a_floor(adapter, publisher) -> None:
    more = [*MARRIOTT, hotel(11, "z@maplehotelgroup.com")]
    for run in RUNS:
        publisher.files[run, "marriott_hotels"] = file(more)
    result = await call_adapter(adapter, "operators.search", {"min_hotels": 2, "max_hotels": 4})
    domains = {row["operator_domain"] for row in result.data["operators"]}
    # Two domains of one company name have five hotels together.
    assert "maplehotels.com" not in domains and "oakmgmt.com" in domains
    assert all(row["count_is"] == "a floor" for row in result.data["operators"])
    notes = " ".join(result.data["notes"])
    assert "works on a floor" in notes and "maplehotels.com" in notes
    assert "topics hotels_managed" in notes


async def test_a_state_is_where_the_hotels_stand(adapter) -> None:
    result = await call_adapter(adapter, "operators.search", {"state": "OH", "min_hotels": 1})
    assert any("not say where the company has its office" in n for n in result.data["notes"])


async def test_a_hotel_asked_as_an_operator_is_sent_to_the_hotel_search(adapter) -> None:
    result = await call_adapter(adapter, "operators.hotels", {"operator": "Courtyard Springfield"})
    assert not result.data["operators"]
    assert "hotels.search" in result.data["notes"][0]
    result = await call_adapter(adapter, "operators.hotels", {"operator": "Globex Lodging"})
    assert "reads as a hotel" not in " ".join(result.data["notes"])


async def test_x8_the_hotels_of_one_state_are_not_the_operators_total(adapter) -> None:
    result = await call_adapter(adapter, "operators.search", {"state": "TX"})
    row = next(r for r in result.data["operators"] if r["operator_domain"] == "maplehotels.com")
    assert (row["hotels"], row["hotels_in_country"], row["count_is"]) == (1, 4, "a floor")
    item = next(p for p in result.primitives if p.title == "maplehotels.com")
    assert "At least 1 branded hotels of those asked for, out of 4," in item.summary
