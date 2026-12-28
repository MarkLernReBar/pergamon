from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, count_reads
from pergamon.providers import store_locations
from pergamon.providers.store_locations import (
    _choose,
    _older_runs,
    _Split,
    _wanted_kinds,
    build_adapters,
)

RUNS = [f"2026-{day}-13-32-30" for day in ("12-19", "12-12", "12-05", "11-28")]
OLD = "2026-08-01-13-32-30"
SEARCH, WHERE, COUNTS, CHANGES = (
    "brands.search",
    "locations.search",
    "brands.counts",
    "brands.changes",
)
TACOS, PUMPS, BANK, TWIN = "Q101", "Q102", "Q103", "Q104"


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def _spot(number: int, code: str | None, **tags: Any) -> dict[str, Any]:
    point = tags.pop("point", [-97.0 - number / 100, 30.0 + number / 100])
    base = {
        "ref": str(number),
        "amenity": "fast_food",
        "@spider": "x",
        "@source_uri": "https://stores.example/api?key=secret",
        "addr:street_address": f"{number} Main Street",
        "addr:city": "Austin",
        "addr:state": "TX",
        "addr:postcode": "78701",
        "addr:country": "US",
        "name": "Taco Barn",
        "brand:wikidata": code,
        "nsi_id": "x-1",
    }
    tags = {key.replace("__", ":"): value for key, value in tags.items()}
    properties = {k: v for k, v in (base | tags).items() if v is not None}
    shape = {"type": "Point", "coordinates": point} if point else None
    return {"type": "Feature", "id": f"id{number}", "properties": properties, "geometry": shape}


def _file(*spots: dict[str, Any], whole: bool = True, spaced: bool = False) -> bytes:
    head = '{"type":"FeatureCollection","dataset_attributes":{"spider:collection_time":'
    head += '"2026-12-14T01:02:03"},"features":['
    separators = None if spaced else (",", ":")
    rows = ",\n".join(json.dumps(spot, separators=separators) for spot in spots)
    return f"{head}\n{rows}{chr(10) + ']}' if whole else ',' + chr(10)}\n".encode()


TACO_ROWS = [
    _spot(1, TACOS, phone="+1 512-555-0101", website="https://tacobarn.example/tx/austin/1"),
    _spot(2, TACOS, addr__city="AUSTIN", opening_hours="Mo-Su 10:00-22:00", drive_through="yes"),
    _spot(3, TACOS, addr__city="Ft Worth", addr__postcode="761021234", email="s3@example.org"),
    _spot(4, TACOS, addr__state="Ohio", addr__city="St. Paris", addr__postcode="43072"),
    _spot(
        5,
        TACOS,
        **{"addr:state": None, "addr:city": None, "addr:street_address": None},
        **{"addr:postcode": None},
        website="https://tacobarn.example/nm/santa-fe/5-elm-st",
    ),
    _spot(
        6,
        TACOS,
        **{"addr:state": None, "addr:city": None, "addr:street_address": None},
        **{"addr:postcode": None, "addr:country": None},
        addr__full="6 Oak Ave, Reno, NV 89501",
    ),
    _spot(7, TACOS, addr__country="PR", addr__state=None, addr__city="Ponce", addr__postcode="007"),
    _spot(8, TACOS, end_date="yes"),
    _spot(9, TACOS, opening_date="2027-03-01"),
    _spot(10, TACOS, addr__country="CA", addr__state="ON", addr__city="Ottawa"),
    _spot(11, TWIN, name="Taco Barn Express"),
]
FILES: dict[tuple[str, str], bytes] = {
    (RUNS[1], "taco_barn"): _file(*TACO_ROWS, spaced=True),
    (RUNS[0], "taco_barn"): _file(TACO_ROWS[0], whole=False),
    (OLD, "taco_barn"): _file(
        # The same shop under a new ID, first by address, then by phone, then by point.
        _spot(1, TACOS, phone="+1 512-555-0101") | {"id": "old1"},
        _spot(2, TACOS, addr__street_address="2 Main St Suite 9", point=None) | {"id": "old2"},
        _spot(3, TACOS, addr__street_address="Near the park") | {"id": "old3"},
        _spot(4, TACOS, addr__state="OH"),
        _spot(20, TACOS, addr__street_address="20 Gone Road"),
        _spot(21, TACOS, end_date="yes"),
    ),
    (RUNS[0], "pumps_us"): _file(
        _spot(1, PUMPS, amenity="fuel", shop="yes", name="Pump King"),
        _spot(2, PUMPS, amenity=None, shop="convenience", name="Pump King"),
        _spot(3, PUMPS, amenity="fuel", name="Pump King"),
        whole=False,
    ),
    (RUNS[0], "pumps_ca"): _file(
        _spot(31, PUMPS, amenity="fuel", addr__street_address="1 main st."),
        _spot(32, PUMPS, amenity="fuel", addr__street_address="32 Main St"),
    ),
    (RUNS[0], "best_bank"): _file(
        *(_spot(n, BANK, amenity="atm", addr__street_address="1 Bank Plaza") for n in range(6)),
        _spot(9, BANK, amenity="bank", name="Best Bank", phone="+1 512-555-0109"),
    ),
    (RUNS[0], "kind_care_us"): _file(
        _spot(1, None, amenity=None, office="insurance", name="Pat Example"),
        _spot(2, None, amenity=None, healthcare="clinic", image="https://a.example/2.png"),
    ),
}


def _count(code: str, name: str | None, split: dict[str, Any], **extra: Any) -> dict[str, Any]:
    row = {"code": code, "atp_brand": name, "nsi_brand": None, "q_title": None, "osm_count": 0}
    return row | {"q_description": None, "atp_splits": split} | extra


def _insights(run: str) -> bytes:
    tacos = {RUNS[0]: 1, RUNS[1]: 9, RUNS[2]: 9, RUNS[3]: 0, OLD: 6}[run]
    rows = [
        _count(
            TACOS,
            "Taco Barn",
            {"US": {"taco_barn": tacos}, "CA": {"taco_barn": int(tacos > 1)}},
            osm_count=400,
            q_title="Taco Barn Incorporated",
        ),
        _count(TWIN, "Taco Barn Express", {"US": {"taco_barn": 1}}),
        _count("Q105", "Abroad Tacos", {"FR": {"abroad_fr": 4}}),
        _count("Q106", None, {}, osm_count=50),
    ]
    if run != OLD:
        rows += [
            _count(PUMPS, "Pump King", {"US": {"pumps_us": 30, "pumps_ca": 28}}),
            _count(BANK, "Best Bank", {"US": {"best_bank": 7}, "PR": {"best_bank": 1}}),
        ]
    return json.dumps({"data": rows}).encode()


def _results(run: str) -> bytes:
    def row(name: str, folder: str, features: int) -> dict[str, Any]:
        path = f"locations/spiders/{folder}{name}.py"
        return {"spider": name, "filename": path, "errors": 0, "features": features}

    rows = [row("kind_care_us", "", 2), row("taco_barn", "", 5)]
    rows.append(row("trees_us", "government/", 900))
    return json.dumps({"count": 3, "results": rows}).encode()


def _label(name: str, code: str, **extra: Any) -> dict[str, Any]:
    tags = {"brand": name, "brand:wikidata": code} | extra.pop("tags", {})
    return {"displayName": name, "tags": tags} | extra


LABELS = {
    "nsi": {
        "brands/advertising/totem": {"items": [_label("Pump King", PUMPS)]},
        "brands/amenity/fast_food": {
            "items": [
                _label(
                    "Taco Barn",
                    TACOS,
                    matchNames=["the barn"],
                    tags={"cuisine": "mexican;taco;pizza", "short_name": "TB"},
                )
            ]
        },
        "brands/amenity/fuel": {"items": [_label("Pump King", PUMPS)]},
        "brands/amenity/bank": {"items": [_label("Best Bank", BANK)]},
        "operators/amenity/toilets": {"items": [_label("Taco Barn", TACOS)]},
    }
}


class Source:
    """The publisher's files. ``change`` maps a path ending to another answer."""

    def __init__(self, change: dict[str, httpx.Response] | None = None) -> None:
        self.change, self.asked = change or {}, []  # type: ignore[var-annotated]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.asked.append(path)
        for ending, answer in self.change.items():
            if path.endswith(ending):
                return answer
        if path == "/runs/history.json":
            # Not in order, and one run without files.
            runs = [RUNS[2], OLD, RUNS[0], RUNS[3], RUNS[1]]
            rows = [{"run_id": run, "insights_url": "x"} for run in runs]
            return httpx.Response(200, json=[{"run_id": "2017-12-14-02-01-04"}, *rows])
        if path.endswith("/nsi.json"):
            return httpx.Response(200, json=LABELS)
        run, _, name = path.removeprefix("/runs/").partition("/")
        if name == "stats/_insights.json":
            return httpx.Response(200, content=_insights(run))
        if name == "stats/_results.json":
            return httpx.Response(200, content=b"" if run == RUNS[1] else _results(run))
        content = FILES.get((run, name.removeprefix("output/").removesuffix(".geojson")))
        return httpx.Response(200, content=content) if content else httpx.Response(404)


@pytest.fixture
def ask(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    monkeypatch.setattr(store_locations, "_RECENT_RUNS", 4)

    async def run(
        capability: str, source: Source | None = None, /, **options: Any
    ) -> tuple[dict[str, Any], Any]:
        transport = httpx.MockTransport(source or Source())
        http = HttpGateway(settings, transport=transport, resolve_dns=False)
        result = await call_adapter(build_adapters(settings, http)[0], capability, options)
        await http.close()
        return result.data, result

    return run


@pytest.mark.parametrize(
    ("counts", "place"),
    [
        ([10, 10, 10, 500, 500], 0),  # Three crawls agree, so the chain did shrink.
        ([63, 93, 3563, 0, 0, 3562, 986, 0], 2),
        ([375, 5537, 5544, 5546, 10760, 12543], 1),  # Two crawls listed stores twice.
        ([0, 24, 979, 98, 46, 48], 2),  # One crawl got far and the rest stopped early.
        ([561, 0, 0, 0], 0),
        ([0, 3, 4, 0], 1),
        ([1300, 1000, 1000, 500], 0),  # Growth is not an error.
        ([1600, 1000, 1000, 500], 1),
        ([395, 1448, 1447, 1447, 1447, 1448, 2896, 2898], 1),  # Older crawls list each store twice.
        ([0, 0, 508, 507, 507, 950, 948, 946], 5),  # These older crawls are just larger.
        ([0, 0], None),
    ],
)
def test_choose_the_newest_whole_crawl(counts: list[int], place: int | None) -> None:
    assert _choose(counts) == place


async def test_search_by_name_reads_the_good_crawl(ask: Callable[..., Any]) -> None:
    data, result = await ask(SEARCH, query="TACO-BARN, Inc.")
    first, second = data["brands"]
    assert (first["brand"], first["locations"], first["matched_on"]) == ("Taco Barn", 9, "name")
    assert first["crawl_dates"] == ["2026-12-12"]
    assert [row["locations"] for row in first["found_by_recent_crawls"]] == [1, 9, 9, 0]
    assert first["categories"] == ["fast food", "mexican", "taco"]
    assert first["countries"] == [
        {"country": "US", "country_name": "United States", "locations": 9},
        {"country": "CA", "country_name": "Canada", "locations": 1},
    ]
    assert "2026-12-19 found 1 places" in first["warnings"][0]
    assert "OpenStreetMap has 400 places" in first["warnings"][1]
    assert second["matched_on"] == "start_of_name"
    assert data["newest_crawl"] == "2026-12-19"
    assert result.primitives[0].identifiers == {"wikidata": TACOS}
    assert result.primitives[0].id == "all-the-places:brand:Q101"
    assert f"https://alltheplaces-data.openaddresses.io/runs/{RUNS[0]}/stats/_insights.json" in (
        result.source_urls
    )


@pytest.mark.parametrize(
    ("query", "brand", "matched"),
    [
        ("tacobarn.com", "Taco Barn", "name"),
        ("The Barn", "Taco Barn", "other_name"),
        ("TB", "Taco Barn", "other_name"),
        ("q101", "Taco Barn", "name"),
        ("best", "Best Bank", "start_of_name"),
        ("king", "Pump King", "part_of_name"),
        ("pump king of texas", "Pump King", "start_of_query"),
        ("pump kinng", "Pump King", "similar_spelling"),
        ("Kind Care", "Kind Care", "name"),
    ],
)
async def test_search_names(ask: Callable[..., Any], query: str, brand: str, matched: str) -> None:
    data, _ = await ask(SEARCH, query=query)
    assert (data["brands"][0]["brand"], data["brands"][0]["matched_on"]) == (brand, matched)


async def test_search_by_type_ranks_by_locations(ask: Callable[..., Any]) -> None:
    data, _ = await ask(SEARCH, category="gas stations")
    # Two crawlers of one size may list the same stores, so the larger is counted.
    assert [(b["brand"], b["locations"]) for b in data["brands"]] == [("Pump King", 30)]
    assert "may list the same stores" in " ".join(data["brands"][0]["warnings"])
    data, _ = await ask(SEARCH, query="bank")
    assert [b["brand"] for b in data["brands"]] == ["Best Bank"]
    assert data["brands"][0]["locations"] == 8  # Puerto Rico counts as US.
    assert "closed or announced places" in data["note"]
    assert "read as a type of chain" in data["note"]
    data, _ = await ask(SEARCH, category="pizza")
    assert data["total"] == 0 and "No covered brand fits pizza" in data["note"]


def _wide_source() -> Source:
    """Chains of several kinds, two of them without a published kind."""
    kinds = {
        "Q1": ("Book Box", "amenity/public_bookcase", 9000),
        "Q2": ("Plug Net", "amenity/charging_station", 8000),
        "Q3": ("Mega Club", "shop/wholesale", 700),
        "Q4": ("Shoe Hall", "shop/shoes", 600),
        "Q5": ("Burger Hut", "amenity/fast_food", 500),
        "Q6": ("Trattoria Uno", "amenity/restaurant", 400),
        "Q7": ("Make of Car", "shop/car", 350),
        "Q8": ("Cut and Go", "shop/hairdresser", 340),
        "Q9": ("Pill Corner", "amenity/pharmacy", 330),
        "Q10": ("Coin Teller", "", 320),
        "Q11": ("The Hat Store", "", 310),
        "Q12": ("Sleep Inn Example", "tourism/hotel", 305),
    }
    nsi: dict[str, Any] = {
        f"brands/{kind}": {"items": [_label(name, code)]}
        for code, (name, kind, _) in kinds.items()
        if kind
    }
    nsi["brands/amenity/fast_food"]["items"].append(_label("Mega Club", "Q3"))
    rows = [
        _count(
            code,
            name,
            {"US": {f"c{code}": size}},
            nsi_brand=name,
            q_description="American operator of bitcoin machines" if code == "Q10" else None,
        )
        for code, (name, _, size) in kinds.items()
    ]
    return Source(
        {
            "nsi.json": httpx.Response(200, json={"nsi": nsi}),
            "_insights.json": httpx.Response(200, json={"data": rows}),
            "_results.json": httpx.Response(200, json={"results": []}),
        }
    )


@pytest.mark.parametrize(
    ("options", "brands"),
    [
        ({"category": "retail"}, ["Mega Club", "Shoe Hall", "Pill Corner", "The Hat Store"]),
        ({"category": "Restaurants"}, ["Burger Hut", "Trattoria Uno"]),
        (
            {"category": "retail and restaurant chains", "min_locations": 400},
            ["Mega Club", "Shoe Hall", "Burger Hut", "Trattoria Uno"],
        ),
        (
            {"category": "hotel and restaurant"},
            ["Burger Hut", "Trattoria Uno", "Sleep Inn Example"],
        ),
        (
            {"category": "chains", "min_locations": 340},
            [
                "Mega Club",
                "Shoe Hall",
                "Burger Hut",
                "Trattoria Uno",
                "Make of Car",
                "Cut and Go",
            ],
        ),
        ({"min_locations": 600}, ["Mega Club", "Shoe Hall"]),
        ({"min_locations": 8000, "include_equipment": True}, ["Book Box", "Plug Net"]),
        ({"category": "charging station"}, ["Plug Net"]),
        ({"query": "book box"}, ["Book Box"]),
        ({"category": "fast food"}, ["Mega Club", "Burger Hut"]),
    ],
)
async def test_wide_types_leave_out_equipment(
    ask: Callable[..., Any], options: dict[str, Any], brands: list[str]
) -> None:
    data, _ = await ask(SEARCH, _wide_source(), **options)
    assert [row["brand"] for row in data["brands"]] == brands


async def test_a_chain_that_the_crawl_mostly_missed_is_named(ask: Callable[..., Any]) -> None:
    rows = [
        _count("Q1", "Acme Farm", {"US": {"acme": 98}}, osm_count=1950),
        _count("Q2", "Acme Abroad", {"US": {"abroad": 90}, "FR": {"abroad": 900}}, osm_count=3000),
        _count("Q3", "Acme Small", {"US": {"small": 200}}, osm_count=310),
        _count("Q4", "Acme Large", {"US": {"large": 700}}, osm_count=700),
    ]
    source = Source({"_insights.json": httpx.Response(200, json={"data": rows})})
    data, _ = await ask(SEARCH, source, country="US", min_locations=300)
    assert [row["brand"] for row in data["brands"]] == ["Acme Large"]
    assert "such as Acme Farm (98 crawled, 1,950 on the map). The map" in data["note"]
    data, _ = await ask(SEARCH, source, country="US")
    assert "on the map" not in data["note"]


async def test_long_list_has_short_rows(ask: Callable[..., Any]) -> None:
    data, result = await ask(SEARCH, _wide_source(), limit=1000, category="chain")
    assert (data["count"], result.page.next_cursor) == (9, None)
    assert data["brands"][0] == {
        "brand": "Mega Club",
        "wikidata_id": "Q3",
        "categories": ["wholesale", "fast food"],
        "kinds": ["amenity/fast_food", "shop/wholesale"],
        "locations": 700,
        "country": "US",
        "crawl_dates": ["2026-12-19"],
        "has_warnings": False,
    }
    assert "Left out 3 brands of equipment at other places, such as Book Box" in data["note"]
    assert "1 of these have no published kind" in data["note"]
    assert "Rows are short" in data["note"]


async def test_search_pages_sizes_and_countries(ask: Callable[..., Any]) -> None:
    data, result = await ask(SEARCH, limit=2)
    assert [b["brand"] for b in data["brands"]] == ["Pump King", "Taco Barn"]
    assert (result.page.total, result.page.next_cursor) == (5, "2")
    assert "trees" not in json.dumps((await ask(SEARCH, limit=100))[0]).casefold()
    data, _ = await ask(SEARCH, min_locations=8, max_locations=9)
    assert [b["brand"] for b in data["brands"]] == ["Taco Barn", "Best Bank"]
    data, _ = await ask(SEARCH, query="abroad tacos")
    assert data["total"] == 0 and "such as Abroad Tacos" in data["note"]
    data, _ = await ask(SEARCH, query="taco barn", country="all")
    assert data["brands"][0]["locations"] == 10
    data, _ = await ask(SEARCH, offset=50)
    assert "offset is past the last of 5 brands" in data["note"]


async def test_locations_give_every_field(ask: Callable[..., Any]) -> None:
    source = Source()
    data, result = await ask(WHERE, source, brand="Taco Barn", limit=50)
    rows = {row["id"]: row for row in data["locations"]}
    # Closed, planned, Canadian and other brands' rows are out.
    assert set(rows) == {f"id{n}" for n in range(1, 8)}
    assert data["total"] == 7 and data["by_status"] == {"open": 7, "closed": 1, "coming_soon": 1}
    assert "Left out 1 closed and 1 coming soon" in data["note"]
    assert rows["id1"]["phone"] == "+1 512-555-0101"
    assert (rows["id1"]["latitude"], rows["id1"]["longitude"]) == (30.01, -97.01)
    assert rows["id1"]["read_from"] == "https://stores.example/api"
    assert "secret" not in json.dumps(data)
    assert rows["id2"]["hours"] == "Mo-Su 10:00-22:00"
    assert rows["id2"]["details"] == {"amenity": "fast_food", "drive_through": "yes"}
    assert (rows["id3"]["zip"], rows["id3"]["email"]) == ("76102", "s3@example.org")
    assert rows["id4"]["state"] == "OH" and rows["id4"]["store_number"] == "4"
    assert (rows["id5"]["city"], rows["id5"]["state"]) == ("Santa Fe", "NM")
    assert rows["id5"]["place_read_from"] == "website"
    six = rows["id6"]
    assert (six["city"], six["state"], six["zip"], six["country"]) == ("Reno", "NV", "89501", "US")
    assert six["place_read_from"] == "address" and rows["id1"]["place_read_from"] is None
    assert rows["id7"]["state"] == "PR"
    assert data["crawls"] == [
        {
            "crawler": "taco_barn",
            "crawl_date": "2026-12-12",
            "store_finder_read_at": "2026-12-14T01:02:03",
            "locations": 9,
            "file_is_whole": True,
        }
    ]
    assert "This uses the crawl of 2026-12-12 with 9" in data["note"]
    assert "CA 1" in data["note"]
    place = next(item for item in result.primitives if item.id.endswith("id3"))
    assert place.address == "3 Main Street, Ft Worth, TX, 76102, US"
    assert place.kind == "place" and place.place_type == "fast food"
    wanted = f"/runs/{RUNS[1]}/output/taco_barn.geojson"
    assert [path for path in source.asked if "/output/" in path] == [wanted]
    assert result.source_urls[0].endswith(wanted)


@pytest.mark.parametrize(
    ("options", "ids"),
    [
        ({"city": "austin, tx"}, ["id1", "id2"]),
        ({"city": "Fort Worth"}, ["id3"]),
        ({"city": "saint paris", "state": "OH"}, ["id4"]),
        ({"zip": "787"}, ["id1", "id2"]),
        ({"zip": "76102"}, ["id3"]),
        ({"state": "new mexico"}, ["id5"]),
        ({"state": "Puerto Rico"}, ["id7"]),
        ({"country": "Puerto Rico"}, ["id7"]),
        ({"country": "canada", "state": "on"}, ["id10"]),
        ({"status": "coming_soon"}, ["id9"]),
        ({"status": "closed"}, ["id8"]),
        ({"kind": "bank"}, []),
    ],
)
async def test_location_filters(
    ask: Callable[..., Any], options: dict[str, Any], ids: list[str]
) -> None:
    data, _ = await ask(WHERE, brand="taco barn", **options)
    assert [row["id"] for row in data["locations"]] == ids


async def test_an_empty_answer_says_why(ask: Callable[..., Any]) -> None:
    note = (await ask(WHERE, brand="taco barn", city="Austen", state="TX"))[0]["note"]
    assert "None of the 9 places fits the city filter" in note
    assert "Cities spelled like that: Austin" in note
    note = (await ask(WHERE, brand="taco barn", city="Reno", state="TX"))[0]["note"]
    assert "no place fits all of them" in note
    note = (await ask(WHERE, brand="taco barn", kind="atm"))[0]["note"]
    assert "Kinds here: fast food" in note
    note = (await ask(WHERE, brand="abroad tacos"))[0]["note"]
    assert "No crawl lists a place of Abroad Tacos in US" in note and "FR 4" in note
    data, _ = await ask(WHERE, brand="zzyzx")
    assert data["brand"] is None and "No recent crawl covers a brand called zzyzx" in data["note"]
    first, _ = await ask(WHERE, brand="taco barn", limit=4)
    rest, _ = await ask(WHERE, brand="taco barn", limit=4, offset=4)
    # By state, then city and street, across pages.
    assert [row["id"] for row in first["locations"]] == ["id5", "id6", "id4", "id7"]
    assert [row["id"] for row in rest["locations"]] == ["id1", "id2", "id3"]
    note = (await ask(WHERE, brand="taco barn", offset=90))[0]["note"]
    assert "offset is past the last of 7 places" in note


async def test_a_name_in_many_brands_asks_which(ask: Callable[..., Any]) -> None:
    data, _ = await ask(WHERE, brand="barn")
    # The Barn is another name of Taco Barn, so it is an exact match.
    assert data["brand"] == "Taco Barn"
    data, _ = await ask(WHERE, brand="express barn")
    assert data["brand"] == "Taco Barn Express"
    assert "No brand is listed as exactly express barn" in data["note"]


async def test_part_of_several_names_is_not_guessed(ask: Callable[..., Any]) -> None:
    rows = [
        _count("Q1", "North Star Gym", {"US": {"a": 9}}),
        _count("Q2", "South Star Gym", {"US": {"b": 9}}),
    ]
    source = Source({"_insights.json": httpx.Response(200, json={"data": rows})})
    data, _ = await ask(WHERE, source, brand="star")
    assert data["brand_matches"] == ["North Star Gym (Q1)", "South Star Gym (Q2)"]
    assert "Pick one" in data["note"]


async def test_two_crawlers_count_a_store_once(ask: Callable[..., Any]) -> None:
    data, _ = await ask(COUNTS, brand="pump king")
    # 1 Main Street and 1 main st. are one fuel station.
    assert data["total"] == 4 and data["by_kind"] == {"fuel": 3, "convenience": 1}
    assert "counted once: 1." in data["note"]
    assert "The file of pumps_us from 2026-12-19 stops early" in data["note"]
    assert [crawl["file_is_whole"] for crawl in data["crawls"]] == [False, True]


async def test_counts_by_group(ask: Callable[..., Any]) -> None:
    data, result = await ask(COUNTS, brand="taco barn", limit=2)
    first = {"state": "TX", "state_name": "Texas", "locations": 3, "addresses": 3, "percent": 42.9}
    assert data["groups"][0] == first
    assert (data["total"], data["total_groups"]) == (7, 5)
    assert "Shows the 2 largest of 5 groups" in data["note"]
    assert (result.primitives[0].value, result.primitives[0].title) == (3, "Taco Barn in TX: 3")
    data, _ = await ask(COUNTS, brand="taco barn", group_by="city")
    assert (data["groups"][0]["state"], data["groups"][0]["locations"]) == ("TX", 2)
    data, _ = await ask(COUNTS, brand="best bank", group_by="kind")
    assert [(g["kind"], g["locations"], g["addresses"]) for g in data["groups"]] == [
        ("atm", 6, 1),
        ("bank", 1, 1),
    ]
    assert "Several rows share an address" in data["note"]
    assert (await ask(COUNTS, brand="best bank", kind="banks"))[0]["total"] == 1
    source = Source()
    data, _ = await ask(COUNTS, source, brand="taco barn", group_by="country")
    assert [(g["country"], g["locations"]) for g in data["groups"]] == [("US", 9), ("CA", 1)]
    assert not any("/output/" in path for path in source.asked)


def _published(*brands: tuple[str, str, str, str, list[int]], **files: bytes) -> Source:
    """A publisher with these brands. One is a code, name, country, crawler and count per run."""
    change = {f"/{name}.geojson": httpx.Response(200, content=file) for name, file in files.items()}
    for at, run in enumerate(RUNS):
        rows = [
            _count(code, name, {country: {crawler: counts[at]}})
            for code, name, country, crawler, counts in brands
            if counts[at]
        ]
        table = httpx.Response(200, json={"data": rows})
        change[f"{run}/stats/_insights.json"] = table
    return Source(change)


async def test_places_without_a_country_are_not_counted_in_one(ask: Callable[..., Any]) -> None:
    def source() -> Source:
        table = httpx.Response(
            200,
            json={"results": [{"spider": "acme", "filename": "a/b/acme.py", "features": 5}]},
        )
        abroad = [_spot(n, None, addr__country="FR", addr__state=None) for n in (2, 3)]
        blank = [_spot(n, None, addr__country=None, addr__state=None) for n in (4, 5)]
        file = httpx.Response(200, content=_file(_spot(1, None), *abroad, *blank))
        return Source({"_results.json": table, "acme.geojson": file})

    data, _ = await ask(SEARCH, source(), limit=100)
    assert "Acme" not in {b["brand"] for b in data["brands"]}
    assert "Left out 1 brands whose crawlers give no country" in data["note"]
    data, result = await ask(SEARCH, source(), query="acme")
    assert data["brands"][0]["locations"] is None
    assert "5 places give no country and are not counted in US" in data["brands"][0]["warnings"][-1]
    assert "not known" in result.primitives[0].summary
    data, _ = await ask(SEARCH, source(), query="acme", country="all")
    assert data["brands"][0]["locations"] == 5
    data, _ = await ask(WHERE, source(), brand="acme")
    assert [row["id"] for row in data["locations"]] == ["id1"]
    assert "Places left out because they give no country: 2." in data["note"]
    assert "FR 2" in data["note"]
    data, _ = await ask(COUNTS, source(), brand="acme", group_by="country")
    assert {g["country"]: g["locations"] for g in data["groups"]} == {"FR": 2, None: 2, "US": 1}


async def test_the_word_null_is_no_country(ask: Callable[..., Any]) -> None:
    tables = [("Q1", "Geo Co", "null", "geo", [9] * 4), ("Q2", "Duo", "null", "duo_us", [8] * 4)]
    data, _ = await ask(SEARCH, _published(*tables), limit=9)
    # The name of the second crawler gives the country.
    found = {b["brand"]: b["locations"] for b in data["brands"]}
    assert found["Duo"] == 8 and "Geo Co" not in found
    row = _count("Q1", "Geo Co", {"US": {"geo": 3}, "null": {"geo": 9}})
    source = Source({"_insights.json": httpx.Response(200, json={"data": [row]})})
    data, _ = await ask(COUNTS, source, brand="geo co", group_by="country")
    assert [(g["country"], g["locations"]) for g in data["groups"]] == [("US", 3), (None, 9)]
    assert not any("/output/" in path for path in source.asked)


@pytest.mark.parametrize(
    ("typed", "label"),
    [
        ("convenience store", "convenience"),
        ("clothing store", "clothes"),
        ("furniture store", "furniture"),
        ("shoe stores", "shoes"),
        ("jewelry store", "jewelry"),
        ("mattress store", "bed"),
        ("electronics store", "electronics"),
        ("cell phone store", "mobile phone"),
        ("sandwich shop", "sandwich"),
        ("sporting goods", "sports"),
        ("bookstore", "books"),
        ("pharmacies", "pharmacy"),
        ("bakeries", "bakery"),
        ("car washes", "car wash"),
        ("real estate", "estate agent"),
        ("auto dealers", "car"),
        ("veterinarian", "veterinary"),
        ("Department Stores", "department store"),
        ("fitness center", "fitness centre"),
        ("food", "fast food"),
        ("toys", "toys"),
    ],
)
def test_types_as_people_say_them(typed: str, label: str) -> None:
    assert _wanted_kinds(typed).fit(label)


@pytest.mark.parametrize(
    ("typed", "label"),
    [
        ("car dealer", "car wash"),
        ("car dealers", "car parts"),
        ("bicycle shop", "bicycle rental"),
        ("party store", "political party"),
        ("clothing store", "convenience"),
    ],
)
def test_a_type_does_not_fit_its_neighbours(typed: str, label: str) -> None:
    assert not _wanted_kinds(typed).fit(label)


async def test_a_name_from_abroad_does_not_hide_a_type(ask: Callable[..., Any]) -> None:
    def source() -> Source:
        return _published(
            ("Q1", "The Bank", "GB", "the_bank", [50] * 4),
            (PUMPS, "Bank Street Pumps", "US", "pumps", [70] * 4),
            (BANK, "Best Bank", "US", "best_bank", [7] * 4),
            ("Q4", "Best", "NO", "best_no", [9] * 4),
        )

    for word in ("bank", "banks"):
        data, _ = await ask(SEARCH, source(), query=word)
        assert [b["brand"] for b in data["brands"]] == ["Best Bank"]
        assert "read as a type of chain" in data["note"]
    data, _ = await ask(SEARCH, source(), query="best")
    assert "Best has no places in US" in data["note"] and data["total"] == 1
    # One brand has the exact name but no store here. The others are choices, not an answer.
    data, _ = await ask(WHERE, source(), brand="best")
    assert data["brand"] is None and data["brand_matches"] == ["Best Bank (Q103)"]
    assert "Best has no places in US" in data["note"] and "NO 9" in data["note"]


async def test_one_store_from_two_crawlers_of_other_kinds(ask: Callable[..., Any]) -> None:
    first = [
        _spot(1, PUMPS, amenity="fuel", addr__street_address="27905 W HWY 176", point=[-97, 30]),
        _spot(2, PUMPS, amenity="fuel", point=None),
        _spot(3, PUMPS, amenity="fuel", point=None, addr__street_address=None),
        # Within one crawler a shop and its pumps stay apart.
        _spot(4, PUMPS, amenity="fuel"),
        _spot(4, PUMPS, amenity=None, shop="convenience") | {"id": "shop4"},
    ]
    shop = {"amenity": None, "shop": "convenience"}
    second = [
        _spot(1, PUMPS, **shop, addr__street_address="27905 IL-176", point=[-97, 30.0015], ref="a"),
        _spot(2, PUMPS, **shop, point=None),
        _spot(3, PUMPS, **shop, point=None, addr__street_address=None) | {"id": "other3"},
        _spot(5, PUMPS, **shop, addr__street_address="Next town", point=[-97, 30.003], ref="b"),
        _spot(6, PUMPS, amenity="atm", addr__street_address="2 Main Street", point=None, ref="c"),
    ]
    source = _published(
        (PUMPS, "Pump King", "US", "pumps_us", [5] * 4), ("Q9", "Other", "US", "x", [1] * 4)
    )
    source.change |= {
        "pumps_us.geojson": httpx.Response(200, content=_file(*first)),
        "stops_us.geojson": httpx.Response(200, content=_file(*second)),
    }
    both = {"US": {"pumps_us": 5, "stops_us": 4}}
    table = {"data": [_count(PUMPS, "Pump King", both)]}
    source.change["_insights.json"] = httpx.Response(200, json=table)
    source.change = {k: v for k, v in source.change.items() if "/stats/" not in k}
    data, _ = await ask(WHERE, source, brand="pump king")
    assert {row["id"] for row in data["locations"]} == {
        *("id1", "id2", "id3", "id4", "shop4"),
        *("id5", "id6"),
    }
    assert "counted once: 3." in data["note"]


async def test_regions_of_other_countries(ask: Callable[..., Any]) -> None:
    def spot(number: int, country: str, state: str | None, city: str) -> dict[str, Any]:
        tags = {"addr:country": country, "addr:state": state, "addr:city": city}
        return _spot(number, TACOS, **tags)

    rows = [
        spot(1, "AU", "WA", "Perth"),
        spot(2, "US", "WA", "Seattle"),
        spot(3, "CA", "Ontario", "Toronto"),
        spot(4, "CA", "ON", "Toronto"),
        spot(5, "IT", "VI", "Vicenza"),
        spot(6, "US", "DC", "Washington, DC"),
        spot(7, "US", "DC", "WASHINGTON"),
        spot(8, "US", "NY", "Port Washington"),
    ]

    async def total(**options: Any) -> list[str]:
        source = Source({"taco_barn.geojson": httpx.Response(200, content=_file(*rows))})
        data, _ = await ask(WHERE, source, brand="taco barn", **options)
        return sorted(row["id"] for row in data["locations"])

    source = Source({"taco_barn.geojson": httpx.Response(200, content=_file(*rows))})
    data, result = await ask(COUNTS, source, brand="taco barn", country="all")
    assert {(g["country"], g["state"], g.get("state_name")): g["locations"]
            for g in data["groups"]} == {
        ("AU", "WA", "Western Australia"): 1,
        ("US", "WA", "Washington"): 1,
        ("CA", "ON", "Ontario"): 2,
        ("IT", "VI", None): 1,
        ("US", "DC", "District of Columbia"): 2,
        ("US", "NY", "New York"): 1,
    }  # fmt: skip
    assert len({item.id for item in result.primitives}) == 6
    assert await total(city="Port Washington") == await total(city="port washington ny") == ["id8"]
    data, _ = await ask(COUNTS, source, brand="taco barn", country="all", group_by="city", limit=1)
    assert (data["groups"][0]["city"], data["groups"][0]["locations"]) == ("Toronto", 2)
    assert await total(country="all", state="Washington") == ["id2"]
    assert await total(country="all", state="western australia") == ["id1"]
    assert await total(country="CA", state="Ontario") == ["id3", "id4"]
    assert await total(country="CA", state="ON") == ["id3", "id4"]
    for city in ("Toronto, ON", "Toronto Ontario", "Toronto, Ontario, Canada", "toronto"):
        assert await total(country="CA", city=city) == ["id3", "id4"]
    assert await total(country="all", city="Perth WA") == ["id1"]
    assert await total(country="CA", city="Toronto, BC") == []
    for city in ("Washington, D.C.", "Washington DC", "washington", "Washington, DC, USA"):
        assert await total(city=city) == ["id6", "id7"]
    assert await total(state="D.C.") == await total(state="Washington DC") == ["id6", "id7"]
    source = Source({"taco_barn.geojson": httpx.Response(200, content=_file(*rows))})
    data, _ = await ask(WHERE, source, brand="taco barn", country="CA", state="Alberta")
    assert "States here: Ontario 1, ON 1" in data["note"]


async def test_the_full_zip_is_kept_and_understood(ask: Callable[..., Any]) -> None:
    for code in ("76102-1234", "761021234", "76102-99"):
        data, _ = await ask(WHERE, brand="taco barn", zip=code)
        assert [row["id"] for row in data["locations"]] == ["id3"]
        assert "The ZIP code was read as 76102" in data["note"]
    assert data["locations"][0]["details"]["postcode"] == "761021234"
    data, _ = await ask(WHERE, brand="taco barn", zip="78701")
    assert "postcode" not in data["locations"][0]["details"]


async def test_a_failed_crawl_does_not_rename_a_brand(ask: Callable[..., Any]) -> None:
    source = _published(("Q1", "Inn Apartments", "US", "inn", [2, 90, 90, 90]))
    for run in RUNS[1:]:
        row = _count("Q1", "Inn", {"US": {"inn": 90}}, nsi_brand="Inn", q_title="Inn & Resorts")
        source.change[f"{run}/stats/_insights.json"] = httpx.Response(200, json={"data": [row]})
    data, _ = await ask(SEARCH, source, query="inn")
    assert (data["brands"][0]["brand"], data["brands"][0]["locations"]) == ("Inn", 90)


async def test_a_new_brand_code_is_not_a_second_brand(ask: Callable[..., Any]) -> None:
    source = _published(
        ("Q1", "Old Bank", "US", "old_bank_us", [0, 0, 348, 348]),
        ("Q2", "Old Bank", "US", "old_bank_us", [347, 348, 0, 0]),
        # Two brands that one crawler finds at the same time stay two.
        ("Q3", "Twin", "US", "twins", [5, 5, 5, 5]),
        ("Q4", "Twin", "US", "twins", [6, 0, 6, 6]),
    )
    data, _ = await ask(SEARCH, source, limit=100)
    codes = {b["wikidata_id"]: b["locations"] for b in data["brands"] if b["wikidata_id"]}
    assert codes == {"Q2": 347, "Q3": 5, "Q4": 6}


async def test_a_small_cut_off_file_is_no_warning(ask: Callable[..., Any]) -> None:
    def source(small: int) -> Source:
        table = {"US": {"main": 100, "side": small}}
        rows = [_spot(n, "Q1", addr__city="Reno", addr__state="NV") for n in range(100)]
        side = [_spot(n, "Q1", addr__city="Waco") for n in range(200, 200 + small)]
        return Source(
            {
                "_insights.json": httpx.Response(200, json={"data": [_count("Q1", "Big", table)]}),
                "main.geojson": httpx.Response(200, content=_file(*rows)),
                "side.geojson": httpx.Response(200, content=_file(*side, whole=False)),
            }
        )

    assert "stops early" not in (await ask(WHERE, source(1), brand="big"))[0]["note"]
    assert "stops early" in (await ask(WHERE, source(9), brand="big"))[0]["note"]


async def test_a_count_carries_the_date_of_its_crawl(ask: Callable[..., Any]) -> None:
    for by in ("state", "country"):
        _, result = await ask(COUNTS, brand="taco barn", group_by=by)
        assert {str(item.observed_at.date()) for item in result.primitives} == {"2026-12-12"}


async def test_a_file_that_is_too_large_is_named(
    ask: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_locations, "_MAX_FILE_BYTES", 300)
    data, _ = await ask(WHERE, brand="taco barn")
    assert "Its file from 2026-12-12 is too large to read here" in data["note"]
    assert "No crawl lists" not in data["note"]


async def test_only_the_largest_crawlers_are_read(ask: Callable[..., Any]) -> None:
    table = {"US": {f"part{n}": 20 - n for n in range(14)}}
    counts = httpx.Response(200, json={"data": [_count("Q1", "Many Parts", table)]})
    data, _ = await ask(COUNTS, Source({"_insights.json": counts}), brand="many parts")
    assert "This brand has 14 crawlers here. The 12 largest were read" in data["note"]
    assert "which leaves out 15 places" in data["note"]


async def test_changes_skip_a_failed_older_crawl(ask: Callable[..., Any]) -> None:
    failed = "2026-08-08-13-32-30"
    history = [{"run_id": run, "insights_url": "x"} for run in (*RUNS, failed, OLD)]
    row = _count(TACOS, "Taco Barn", {"US": {"taco_barn": 1}})
    source = Source(
        {
            "history.json": httpx.Response(200, json=history),
            f"{failed}/stats/_insights.json": httpx.Response(200, json={"data": [row]}),
            f"{failed}/stats/_results.json": httpx.Response(200, content=b""),
        }
    )
    data, _ = await ask(CHANGES, source, brand="taco barn", since="2026-08-15")
    assert data["compared_crawls"]["before"][0]["crawl_date"] == "2026-08-01"


async def test_kept_files_are_dropped(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_locations, "_RECENT_RUNS", 4)
    source = Source()
    http = HttpGateway(settings, transport=httpx.MockTransport(source), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]

    async def reads() -> tuple[int, int]:
        await call_adapter(adapter, CHANGES, {"brand": "taco barn", "since": "2026-08-15"})
        files = sum(path.endswith("taco_barn.geojson") for path in source.asked)
        return files, sum(path == f"/runs/{OLD}/stats/_insights.json" for path in source.asked)

    assert await reads() == await reads() == (2, 1)
    # Past the limit both the files and the older count files are let go.
    monkeypatch.setattr(store_locations, "_KEPT_BYTES", store_locations._CATALOG_BYTES)
    assert await reads() == (4, 2)
    await http.close()


async def test_personal_rows_are_labelled(ask: Callable[..., Any]) -> None:
    data, _ = await ask(WHERE, brand="kind care")
    assert [row["may_be_personal"] for row in data["locations"]] == [True, False]
    assert "one person's name" in data["note"]
    assert data["wikidata_id"] is None and data["locations"][1]["image"]


async def test_changes_pair_moved_ids(ask: Callable[..., Any]) -> None:
    data, result = await ask(CHANGES, brand="taco barn", since="2026-08-15", state="TX")
    assert (data["locations_before"], data["locations_after"]) == (4, 3)
    assert [row["street"] for row in data["closed"]] == ["20 Gone Road"]
    assert data["opened"] == [] and data["by_state"] == [{"state": "TX", "opened": 0, "closed": 1}]
    assert result.primitives[0].labels == ["closed"]
    assert data["compared_crawls"]["before"][0]["crawl_date"] == "2026-08-01"
    assert "A moved store shows up as both" in data["note"]
    data, _ = await ask(CHANGES, brand="taco barn", change="opened")
    assert data["opened_total"] == 3 and "closed" not in data
    assert {row["id"] for row in data["opened"]} == {"id5", "id6", "id7"}
    assert "This is a large change" in data["note"]


async def test_changes_pair_by_phone_and_flag_a_large_drop(
    ask: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    old = [_spot(n, TACOS, addr__city="New York", addr__state="NY") for n in range(1, 9)]
    moved = _spot(50, TACOS, phone="+1 512-555-0150", point=None, addr__state="NY")
    other = _spot(51, TACOS, phone="+1 512-555-0150", point=None, addr__state="NY")
    monkeypatch.setitem(FILES, (OLD, "taco_barn"), _file(*old, moved))
    monkeypatch.setitem(FILES, (RUNS[1], "taco_barn"), _file(*old[:6], other))
    data, _ = await ask(CHANGES, brand="taco barn", since="2026-08-15")
    assert (data["opened_total"], data["closed_total"]) == (0, 2)
    assert "This is a large change" in data["note"]
    assert (await ask(WHERE, brand="taco barn", city="NYC"))[0]["total"] == 6
    for city in ("New York City", "New York City, NY, USA"):
        assert (await ask(WHERE, brand="taco barn", city=city))[0]["total"] == 6


async def test_changes_without_a_past(ask: Callable[..., Any]) -> None:
    data, _ = await ask(CHANGES, brand="pump king", since="2026-08-15")
    assert "nothing to compare" in data["note"] and data["total"] == 0
    data, _ = await ask(CHANGES, brand="taco barn", since="2026-01-15")
    assert "nothing to compare" in data["note"]
    with pytest.raises(InvalidOptions, match="2026-12-12"):
        await ask(CHANGES, brand="taco barn", since="2026-12-12")


async def test_a_chain_marked_closed_throughout_is_shown(
    ask: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_spot(n, TACOS, end_date="yes") for n in range(1, 8)]
    monkeypatch.setitem(FILES, (RUNS[1], "taco_barn"), _file(*rows))
    data, _ = await ask(WHERE, brand="taco barn")
    assert data["total"] == 7 and "more likely a mistake" in data["note"]


async def test_missing_files(ask: Callable[..., Any]) -> None:
    source = Source({"taco_barn.geojson": httpx.Response(404)})
    data, _ = await ask(WHERE, source, brand="taco barn")
    assert data["total"] == 0 and "Its file from 2026-12-12 is gone" in data["note"]
    source = Source({"nsi.json": httpx.Response(500)})
    data, _ = await ask(SEARCH, source, query="taco barn")
    assert data["brands"][0]["categories"] == [] and "categories could not be read" in data["note"]
    source = Source({f"{RUNS[0]}/stats/_insights.json": httpx.Response(200, content=b"")})
    data, _ = await ask(SEARCH, source, query="taco barn")
    assert data["newest_crawl"] == "2026-12-12"
    assert "count file of crawl 2026-12-19 is empty" in data["note"]


@pytest.mark.parametrize("ending", ["history.json", "_insights.json", "taco_barn.geojson"])
async def test_publisher_errors_are_raised(ask: Callable[..., Any], ending: str) -> None:
    with pytest.raises(UpstreamError):
        await ask(WHERE, Source({ending: httpx.Response(500)}), brand="taco barn")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (WHERE, {}),
        (WHERE, {"brand": "x", "country": "Atlantis"}),
        (WHERE, {"brand": "x", "state": "Ontario"}),
        (WHERE, {"brand": "x", "city": "Austin, TX", "state": "OH"}),
        (WHERE, {"brand": "x", "limit": 501}),
        (WHERE, {"brand": "x", "url": "https://a.example"}),
        (SEARCH, {"min_locations": 5, "max_locations": 4}),
        (SEARCH, {"limit": 1001}),
        (COUNTS, {"brand": "x", "group_by": "country", "state": "TX"}),
        (COUNTS, {"brand": "x", "limit": 501}),
        (CHANGES, {"brand": "x", "since": "2025-01-01"}),
        (CHANGES, {"brand": "x", "limit": 201}),
    ],
)
async def test_bad_options(
    ask: Callable[..., Any], capability: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(capability, **options)


def test_descriptor(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    found = adapter.descriptor
    assert found.license is not None and found.license.startswith("CC0-1.0")
    assert {c.id for c in found.capabilities} == adapter.primitive_capabilities()


@pytest.mark.parametrize(
    ("series", "older"),
    [
        ({"acme_farm": [40, 96, 0, 57, 0, 2479, 2480]}, {"acme_farm": 5}),
        ({"acme_farm": [0, 0, 0, 0, 24, 0, 0]}, {"acme_farm": 4}),
        ({"acme_farm": [900, 0, 899, 0, 2479, 2480]}, {"acme_farm": 4}),
        # Three recent crawls agree, so the older ones listed each store twice or it shrank.
        ({"acme_farm": [900, 899, 900, 0, 1800, 1800]}, {}),
        # The first page only, week after week.
        ({"acme_farm": [68, 68, 68, 68, 12_000, 12_100]}, {"acme_farm": 4}),
        # The crawler goes on under another name.
        ({"acme_farm": [0, 0, 0, 0, 2479], "acme_farm_us": [2500, 2500, 2500, 2500, 0]}, {}),
        ({"acme_farm": [2479, 2480, 0, 0, 2500]}, {}),
    ],
)
def test_the_last_good_crawl_of_a_failing_crawler(
    series: dict[str, list[int]], older: dict[str, int]
) -> None:
    assert _older_runs(series, 4) == older


@pytest.mark.parametrize(
    ("counts", "mapped", "older"),
    [
        ([890, 890, 892, 892, 6463], 950, {}),  # The old crawls listed something else.
        ([136, 136, 136, 136, 1351], 1170, {"acme_farm": 4}),
        ([890, 890, 892, 892, 6463], 0, {}),  # Not on the map, and the number moves.
        ([68, 68, 68, 68, 12_000], 0, {"acme_farm": 4}),
    ],
)
def test_a_much_larger_old_crawl_must_fit_the_map(
    counts: list[int], mapped: int, older: dict[str, int]
) -> None:
    assert _older_runs({"acme_farm": counts}, 4, {"acme_farm": mapped}) == older


async def test_a_chain_whose_crawler_fails_now_keeps_its_last_good_count(
    ask: Callable[..., Any],
) -> None:
    source = _published(("Q201", "Acme Farm", "US", "acme_farm", [40, 96, 0, 57]))
    for run, count in zip((*RUNS, OLD), (40, 96, 0, 57, 2479), strict=True):
        row = {"spider": "acme_farm", "filename": "locations/spiders/a.py", "features": count}
        source.change[f"{run}/stats/_results.json"] = httpx.Response(200, json={"results": [row]})
    table = [_count("Q201", "Acme Farm", {"US": {"acme_farm": 2479}})]
    source.change[f"{OLD}/stats/_insights.json"] = httpx.Response(200, json={"data": table})
    data, _ = await ask(SEARCH, source, query="acme farm")
    (brand,) = data["brands"]
    assert (brand["locations"], brand["crawl_dates"]) == (2479, ["2026-08-01"])
    assert brand["found_by_recent_crawls"][-1] == {"crawl_date": "2026-08-01", "locations": 2479}
    assert any("stores may have opened or closed since" in text for text in brand["warnings"])
    data, _ = await ask(SEARCH, source, country="US", min_locations=300)
    assert [one["brand"] for one in data["brands"]] == ["Acme Farm"]


@pytest.mark.parametrize(
    ("listed", "stores", "said"),
    [
        (1893, 660, "pharmacy 620, fuel 610"),
        (655, 655, None),  # The crawler lists only the stores again.
        (2600, 2600, "its number has changed since"),
    ],
)
async def test_departments_of_a_store_are_no_stores(
    ask: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    listed: int,
    stores: int,
    said: str | None,
) -> None:
    split = _Split("2026-12-01", 1900, 660, {"pharmacy": 620, "fuel": 610})
    held = {("acme_club_us", "Q202"): {"US": split}}
    monkeypatch.setattr(store_locations, "_measured_splits", lambda: held)
    source = _published(("Q202", "Acme Club", "US", "acme_club_us", [listed] * 4))
    (brand,) = (await ask(SEARCH, source, query="acme club"))[0]["brands"]
    assert brand["locations"] == stores
    assert brand.get("places_listed") == (listed if listed != stores else None)
    text = " ".join(brand["warnings"])
    assert said in text if said else "at those stores" not in text


async def test_the_list_of_a_franchisee_is_not_added(ask: Callable[..., Any]) -> None:
    source = _published(
        ("Q203", "Acme Chicken", "US", "acme_chicken_us", [3000] * 4),
        ("Q203", "Acme Chicken", "US", "example_foods_us", [700] * 4),
        ("Q203", "Acme Chicken", "US", "acme_chicken_pr", [50] * 4),
    )
    rows: dict[str, int] = {"acme_chicken_us": 3000, "example_foods_us": 700, "acme_chicken_pr": 50}
    table = httpx.Response(200, json={"data": [_count("Q203", "Acme Chicken", {"US": rows})]})
    source.change = {f"{run}/stats/_insights.json": table for run in RUNS}
    (brand,) = (await ask(SEARCH, source, query="acme chicken"))[0]["brands"]
    assert brand["locations"] == 3050
    assert any("Not added: example_foods_us" in text for text in brand["warnings"])


async def test_counts_name_the_stores_behind_the_places(ask: Callable[..., Any]) -> None:
    def place(number: int, at: int, **tags: Any) -> dict[str, Any]:
        spot = {"amenity": None, "addr__street_address": f"{at} Main Street"} | tags
        return _spot(number, "Q202", name="Acme Club", point=[-97.0 - at, 30.0], **spot)

    source = _published(
        ("Q202", "Acme Club", "US", "acme_club_us", [9] * 4),
        acme_club_us=_file(
            *(place(n, n, shop="wholesale") for n in (1, 2, 3)),
            place(4, 4, shop="wholesale", end_date="yes"),
            *(place(10 + n, n, amenity="pharmacy") for n in (1, 2, 3)),
            # The pumps stand across the road under a number of their own.
            place(21, 40, amenity="fuel"),
            place(22, 1, amenity="atm"),
        ),
    )
    data, _ = await ask(COUNTS, source, brand="acme club")
    assert data["stores"] == 3
    assert data["by_kind"]["pharmacy"] == 3


async def test_the_number_a_chain_states_stands_beside_the_count(
    ask: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    stated = {"stores": 700, "as_of": "2026-10-31", "covers": "the US", "url": "https://a.example/"}
    monkeypatch.setattr(store_locations, "_stated", lambda: {"acme club": stated})
    for listed, short in ((400, True), (690, False)):
        source = _published(("Q202", "Acme Club", "US", "acme_club_us", [listed] * 4))
        (brand,) = (await ask(SEARCH, source, query="acme club"))[0]["brands"]
        assert brand["stated_by_chain"] == stated
        assert any("itself states 700 stores" in text for text in brand["warnings"]) is short


def test_stated_numbers_name_their_page() -> None:
    held = store_locations._stated.__wrapped__()
    assert all(row["url"].startswith("https://") and row["stores"] > 300 for row in held.values())


@pytest.mark.parametrize(
    ("listed", "covers", "said"),
    [
        (400, "the US", "so stores are missing here"),
        (900, "the US", "fewer than the 900 crawled"),
        (900, "the US, more than", ""),
        (690, "the US", ""),
    ],
)
async def test_x4_a_stated_and_a_crawled_count_are_shown_together(
    ask: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    listed: int,
    covers: str,
    said: str,
) -> None:
    """X4: neither number wins without a word, whichever of the two is larger."""
    stated = {"stores": 700, "as_of": "2026-10-31", "covers": covers, "url": "https://a.example/"}
    monkeypatch.setattr(store_locations, "_stated", lambda: {"acme club": stated})
    source = _published(("Q202", "Acme Club", "US", "acme_club_us", [listed] * 4))
    data, result = await ask(SEARCH, source, query="acme club")
    (brand,) = data["brands"]
    assert (brand["locations"], brand["stated_by_chain"]) == (listed, stated)
    summary = result.primitives[0].summary
    assert summary.startswith(f"{listed} locations in US")
    if said:
        assert said in summary and "700 stores" in summary and "2026-10-31" in summary
        assert any(said in text for text in brand["warnings"])
    else:
        assert "700" not in summary


async def test_a_short_row_keeps_the_number_that_the_chain_states(
    ask: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A limit over 100 gives short rows. They still warn that stores are missing."""
    stated = {"stores": 700, "as_of": "2026-10-31", "covers": "the US", "url": "https://a.example/"}
    monkeypatch.setattr(store_locations, "_stated", lambda: {"acme club": stated})
    for listed, short in ((400, True), (690, False)):
        source = _published(("Q202", "Acme Club", "US", "acme_club_us", [listed] * 4))
        (brand,) = (await ask(SEARCH, source, query="acme club", limit=200))[0]["brands"]
        assert "warnings" not in brand and brand["stated_by_chain"] == stated
        assert brand["has_warnings"] is short


async def test_a_page_in_place_of_a_file_is_not_kept(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files on disk are read for days. A page that says to come back later must not be one."""
    monkeypatch.setattr(store_locations, "_RECENT_RUNS", 4)
    source = Source({"taco_barn.geojson": httpx.Response(200, text="<html>Try later</html>")})
    kept = settings.model_copy(update={"lakehouse_dir": tmp_path})
    http = HttpGateway(kept, transport=httpx.MockTransport(source), resolve_dns=False)
    adapter = build_adapters(kept, http)[0]
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, WHERE, {"brand": "taco barn"})
    source.change.clear()
    assert (await call_adapter(adapter, WHERE, {"brand": "taco barn"})).data["locations"]
    await http.close()


async def test_a_comparison_without_one_of_its_files_is_an_error(ask: Callable[..., Any]) -> None:
    """Every store of a file that did not come would look closed."""
    crawlers = {"US": {"acme_a": 2, "acme_b": 2}}
    change = {
        f"{run}/stats/_insights.json": httpx.Response(
            200, json={"data": [_count("Q202", "Acme Club", crawlers)]}
        )
        for run in (*RUNS, OLD)
    }
    for name, first in (("acme_a", 1), ("acme_b", 3)):
        spots = [_spot(n, "Q202", name="Acme Club") for n in (first, first + 1)]
        change[f"/{name}.geojson"] = httpx.Response(200, content=_file(*spots))
    asked = {"brand": "acme club", "since": "2026-08-15"}
    data, _ = await ask(CHANGES, Source(dict(change)), **asked)
    assert data["total"] == 0 and data["compared_crawls"]["after"]
    broken = {f"{RUNS[0]}/output/acme_b.geojson": httpx.Response(403, text="Forbidden")} | change
    with pytest.raises(UpstreamError):
        await ask(CHANGES, Source(broken), **asked)


@pytest.mark.parametrize("run", [RUNS[1], OLD])
@pytest.mark.parametrize("fault", ["gone", "too large"])
async def test_a_comparison_needs_the_places_of_both_crawls(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, run: str, fault: str
) -> None:
    """X5. A file that is not there would make every store look opened or closed."""
    monkeypatch.setattr(store_locations, "_RECENT_RUNS", 4)
    monkeypatch.setattr(store_locations, "_MAX_FILE_BYTES", 5_000)
    path = f"{run}/output/taco_barn.geojson"
    broken = httpx.Response(404) if fault == "gone" else httpx.Response(200, content=b" " * 6_000)
    source = Source({path: broken})
    http = HttpGateway(settings, transport=httpx.MockTransport(source), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    asked = {"brand": "taco barn", "since": "2026-08-15"}
    with pytest.raises(UpstreamError, match=f"cannot be compared.*{run[:10]} is {fault}") as caught:
        await call_adapter(adapter, CHANGES, asked)
    assert caught.value.retryable is (fault == "gone")
    if fault == "gone":  # A file that comes back is read by the next call.
        source.change.clear()
        data = (await call_adapter(adapter, CHANGES, asked)).data
        assert data["locations_before"] and data["locations_after"]
    await http.close()


async def test_a_list_without_any_file_is_marked_as_incomplete(ask: Callable[..., Any]) -> None:
    source = Source({"taco_barn.geojson": httpx.Response(404)})
    for capability in (WHERE, COUNTS):
        with count_reads() as reads:
            data, _ = await ask(capability, source, brand="taco barn")
        assert data["total"] == 0 and "is gone" in data["note"]
        assert reads.failed


@pytest.mark.parametrize("fault", ["empty", "header only", "no places", "another brand"])
async def test_a_file_without_the_counted_places_is_no_closed_chain(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """X5. The crawl counted places of the brand, so a file without one of them is a failed read."""
    monkeypatch.setattr(store_locations, "_RECENT_RUNS", 4)
    good = FILES[(RUNS[1], "taco_barn")]
    content = {
        "empty": b"",
        "header only": good.split(b"\n")[0],
        "no places": b'{"type":"FeatureCollection","features":[]}',
        "another brand": good.replace(b"Q", b"Q9"),
    }[fault]
    answers = []
    for run in (RUNS[1], OLD):
        source = Source({f"{run}/output/taco_barn.geojson": httpx.Response(200, content=content)})
        http = HttpGateway(settings, transport=httpx.MockTransport(source), resolve_dns=False)
        adapter = build_adapters(settings, http)[0]
        asked = {"brand": "taco barn", "since": "2026-08-15"}
        with pytest.raises(UpstreamError, match="cannot be compared.*holds none of the places"):
            await call_adapter(adapter, CHANGES, asked)
        if run == RUNS[1]:
            for capability in (WHERE, COUNTS):
                with count_reads() as reads:
                    found = await call_adapter(adapter, capability, {"brand": "taco barn"})
                assert found.data["total"] == 0 and reads.failed
                assert "The places of taco_barn are missing" in found.data["note"]
                assert "No crawl lists a place" not in found.data["note"]
        source.change.clear()  # The next call reads the good file.
        if fault != "another brand":
            answers.append((await call_adapter(adapter, CHANGES, asked)).data)
        await http.close()
    assert all(data["locations_before"] and data["locations_after"] for data in answers)


async def test_one_file_without_its_places_of_two_is_marked(ask: Callable[..., Any]) -> None:
    """X5. The other file still answers, and the sum has a hole."""
    source = Source({"pumps_us.geojson": httpx.Response(200, content=b"")})
    with count_reads() as reads:
        data, _ = await ask(WHERE, source, brand="pump king")
    assert data["total"] and "are missing" in data["note"] and reads.failed


async def test_a_page_on_another_site_is_no_website_of_a_store(ask: Callable[..., Any]) -> None:
    page = "https://www.facebook.com/tacobarnaustin"
    sites = {
        1: "https://tacobarn.example/tx/austin/1",
        2: page,
        3: "tacobarn.example;https://austin.example.com",
    }
    content = _file(*(_spot(n, TACOS, website=site) for n, site in sites.items()))
    answer = httpx.Response(200, content=content)
    data, result = await ask(WHERE, Source({"taco_barn.geojson": answer}), brand="taco barn")
    rows = {row["id"]: row for row in data["locations"]}
    fields = ("website", "web_page", "website_text")
    assert [tuple(rows[f"id{n}"][field] for field in fields) for n in sites] == [
        (sites[1], None, None),
        (None, page, None),
        ("tacobarn.example", None, sites[3]),
    ]
    urls = {place.attributes["id"]: place.url for place in result.primitives}
    assert (urls["id1"], urls["id2"]) == (sites[1], page)
