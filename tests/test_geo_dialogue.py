"""Conversational geography: framing text, record fields, and selection by intent.

These cases use entities other than any evaluation example. They cover the shared
phrase extractor, postal direction, record-field requests, reverse nested locations,
recall concern/supplier selection, Swiss station codes, directory spelling, and the
ambiguous or irrelevant requests that must not become a confident lookup.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import Route, call
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute, collect
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def validated(registry: ProviderRegistry, route: Route | None) -> Route:
    assert route is not None
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    return route


def only(route: Route) -> RecordCall:
    assert len(route.calls) == 1
    return route.calls[0]


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="place", title=title, facts=facts)


class StubRun:
    """Pages keyed by query option, so a spelling retry can answer differently."""

    def __init__(
        self,
        pages: dict[tuple[str, str], list[Record]],
        limit: int | None = None,
        by_query: dict[str, list[Record]] | None = None,
    ):
        self.pages = pages
        self.by_query = by_query or {}
        self.request = SimpleNamespace(limit=limit)
        self.notes: list[tuple[str, bool]] = []
        self.columns: list[tuple[str, ...]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        query = str(item.options.get("query", ""))
        rows = self.by_query.get(query)
        if rows is None:
            rows = self.pages.get((item.provider, item.capability), [])
        return [Pick(0, row) for row in rows]

    async def read(
        self, item: RecordCall, size: int = 10, *, columns: tuple[str, ...] = (), **_: object
    ) -> list[Pick]:
        self.columns.append(columns)
        return self._page(item)[:size]

    async def read_many(
        self, items: list[RecordCall], size: int, *, columns: tuple[str, ...] = (), **_: object
    ) -> list[list[Pick]]:
        return [await self.read(item, size, columns=columns) for item in items]


def geo(capability: str, *, provider: str = "photon", **extra: object) -> PlaceRoute:
    return PlaceRoute(
        calls=[call(provider, capability)],
        target=extra.pop("target", None),
        **extra,
    )


# Routing: postal code inside framing text keeps the code and the country.
def test_postal_code_in_a_framed_delivery_stays_a_postal_lookup(registry):
    route = validated(
        registry,
        interpret(
            "Our courier is delivering to ZIP 04101. Which city and state does the postal "
            "record give, and what latitude is stored for the code?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    item = only(route)
    assert (item.provider, item.capability) == ("zippopotam", "postal.lookup")
    assert item.options == {"country": "US", "postal_code": "04101"}
    assert route.target == "04101" and "state_code" in route.fields


def test_postal_code_with_a_descriptive_place_clause_uses_the_named_country(registry):
    item = only(
        validated(
            registry,
            interpret(
                "A German parcel is addressed to 01067 in Saxony. Which city is that, and "
                "what longitude is recorded?"
            ),
        )
    )
    assert item.options == {"country": "DE", "postal_code": "01067"}


# Routing: a place in framing text asked for its codes goes to the postal publisher.
def test_a_framed_city_asking_for_its_zip_uses_the_city_postal_directory(registry):
    route = validated(
        registry,
        interpret(
            "We ship to Ketchikan in Alaska. Which ZIP code does the city use, and what "
            "coordinates does the postal record carry?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    item = only(route)
    assert (item.provider, item.capability) == ("zippopotam", "city.postal_codes")
    assert item.options == {"country": "US", "state": "AK", "city": "Ketchikan"}


# Routing: a record-field request belongs to the map record, not the postal publisher.
def test_a_map_record_question_keeps_the_map_index_and_its_postal_fields(registry):
    route = validated(
        registry,
        interpret(
            "Leavenworth is a small town in Washington State. Which ZIP code and which state "
            "does the map record show for it?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    item = only(route)
    assert (item.provider, item.capability) == ("photon", "places.search")
    assert item.options["query"] == "Leavenworth"
    assert "postcode" in route.fields and "state" in route.fields


def test_a_recorded_country_and_coordinate_come_from_the_city_gazetteer(registry):
    route = validated(
        registry,
        interpret(
            "Which country and which longitude are recorded for Quito, the Ecuadorian capital city?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    item = only(route)
    assert (item.provider, item.capability) == ("openmeteo", "geocoding.search")
    assert item.options["name"] == "Quito, Ecuador"
    assert route.region == "Ecuador"
    assert route.alternatives and route.alternatives[0].provider == "photon"


def test_an_administrative_question_in_a_later_clause_still_names_the_city(registry):
    route = validated(
        registry,
        interpret(
            "Which province is the city of Mendoza in, and what latitude does the record carry?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    assert route.target == "Mendoza"
    assert only(route).options["name"] == "Mendoza"


def test_reverse_lookup_with_a_named_feature_reads_more_than_one_record(registry):
    route = validated(
        registry,
        interpret(
            "A reverse lookup at 48.8584, 2.2945 lands beside a tower. Which city and "
            "postcode does the record list?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    item = only(route)
    assert (item.provider, item.capability) == ("photon", "places.reverse")
    assert item.options["latitude"] == 48.8584 and item.options["limit"] > 1
    assert "street" in route.fields and "postcode" in route.fields


def test_a_coordinate_decimal_is_not_read_as_a_postal_code(registry):
    route = validated(
        registry, interpret("What is at 41.8781, -87.6298? Which place does the list record?")
    )
    assert only(route).capability == "places.reverse"


# Routing: recalls read the plural badge, the concern, and a ruled-out filer.
def test_a_plural_model_badge_is_singular_for_the_recall_directory(registry):
    route = validated(
        registry,
        interpret("Were 2021 Kia Sorentos recalled over their fuel pump? Which campaign applies?"),
    )
    item = only(route)
    assert item.options["make"] == "Kia" and item.options["model"] == "Sorento"
    assert isinstance(route, PlaceRoute) and "fuel" in route.demand


def test_a_singular_badge_ending_in_s_is_not_pluralised_down(registry):
    item = only(
        validated(
            registry,
            interpret("Some 2016 Ford Focus cars were recalled over their door latch."),
        )
    )
    assert item.options["model"] == "Focus"


def test_a_supplier_ruled_out_is_kept_as_an_exclusion(registry):
    route = validated(
        registry,
        interpret(
            "One 2019 Ram 1500 recall was filed by a supplier rather than Ram itself. "
            "Which supplier was it?"
        ),
    )
    assert isinstance(route, PlaceRoute) and route.exclude == ("ram",)
    assert only(route).options["model"] == "1500"


# Routing: Swiss station codes are rail records even without "train" in the question.
def test_a_uic_station_code_routes_to_the_station_directory(registry):
    route = validated(registry, interpret("What UIC station code is recorded for Basel SBB?"))
    assert isinstance(route, PlaceRoute)
    assert only(route).options["query"] == "Basel SBB"
    assert "id" in route.fields


def test_a_named_as_station_ignores_the_contrasting_stops(registry):
    route = validated(
        registry,
        interpret(
            "Which UIC code does the Swiss station known as Brig carry, not its neighbouring stops?"
        ),
    )
    assert route.target == "Brig" and route.unique is True


def test_bike_networks_keep_the_named_city_and_the_fields_to_cite(registry):
    route = validated(
        registry,
        interpret(
            "Which bike-share schemes operate in Seville, and what coordinates are recorded "
            "for them?"
        ),
    )
    assert isinstance(route, PlaceRoute)
    assert only(route).options["query"] == "Seville"
    assert "city" in route.fields and "country" in route.fields


@pytest.mark.parametrize(
    "question",
    [
        "Which ZIP code applies to this order?",
        "Which region and which latitude are recorded for it?",
        "What latitude are you working at?",
        "What is the capital of France?",
        "Where is my parcel?",
        "Which postal code should I put on the form?",
    ],
)
def test_underspecified_or_unrelated_questions_do_not_become_a_lookup(registry, question):
    result = interpret(question)
    if result is not None:
        assert result.clarify or result.unsupported
        validated(registry, result)


# Selection: the requested publisher fields travel with the read.
async def test_postal_selection_requests_the_publisher_fields():
    run = StubRun(
        {
            ("zippopotam", "postal.lookup"): [
                record(
                    "z",
                    "Portland, Maine, 04101, US",
                    name="Portland",
                    place_name="Portland",
                    state="Maine",
                    state_code="ME",
                    latitude=43.66,
                    longitude=-70.25,
                )
            ]
        }
    )
    route = geo("postal.lookup", provider="zippopotam", target="04101", fields=("state_code",))
    rows = await collect(run, route)
    assert rows and rows[0].fields["state_code"].value == "ME"
    assert run.columns[0] == ("state_code",)


async def test_recall_selection_keeps_the_record_describing_the_concern():
    run = StubRun(
        {
            ("nhtsa", "recalls.by_vehicle"): [
                record("a", "Recall A: ENGINE", campaign="A", component="ENGINE"),
                record("b", "Recall B: FUEL PUMP", campaign="B", component="FUEL PUMP"),
            ]
        }
    )
    route = geo(
        "recalls.by_vehicle",
        provider="nhtsa",
        demand=("fuel", "pump"),
        fields=("campaign",),
    )
    rows = await collect(run, route)
    assert [row.fields["campaign"].value for row in rows] == ["B"]


async def test_recall_selection_honours_the_ruled_out_filer():
    run = StubRun(
        {
            ("nhtsa", "recalls.by_vehicle"): [
                record("a", "Recall A: LATCH", campaign="A", manufacturer="Ram Trucks"),
                record("b", "Recall B: LATCH", campaign="B", manufacturer="Supplier Parts"),
            ]
        }
    )
    route = geo("recalls.by_vehicle", provider="nhtsa", exclude=("ram",), limit=1)
    rows = await collect(run, route)
    assert [row.fields["campaign"].value for row in rows] == ["B"]
    assert any("filtered" in message for message, _ in run.notes)


async def test_directory_matches_an_accented_city_name():
    run = StubRun(
        {
            ("citybikes", "networks.search"): [
                record("a", "Velhop", address="Strasbourg, FR", city="Strasbourg", country="FR"),
                record("b", "Bixi", address="Montréal, QC, CA", city="Montréal, QC", country="CA"),
            ]
        }
    )
    rows = await collect(run, geo("networks.search", provider="citybikes", target="Montreal"))
    assert [row.key for row in rows] == ["b"]


async def test_a_directory_miss_is_retried_with_a_shorter_query():
    run = StubRun(
        {("citybikes", "networks.search"): []},
        by_query={"montr": [record("b", "Bixi", address="Montréal, QC, CA", city="Montréal, QC")]},
    )
    route = PlaceRoute(
        calls=[call("citybikes", "networks.search", query="Montreal")], target="Montreal"
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["b"]
    assert any("shorter query" in message for message, _ in run.notes)


async def test_a_local_language_country_name_still_meets_its_region_code():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("br", "Paraty", place_type="city", country="Brasil", country_code="BR"),
                record("uy", "Paraty", place_type="city", country="Uruguay", country_code="UY"),
            ]
        }
    )
    route = geo(
        "places.search",
        target="Paraty",
        region="Brazil",
        region_codes=("BR",),
        unique=True,
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["br"]


async def test_a_title_match_outweighs_the_same_word_in_a_summary():
    run = StubRun(
        {
            ("nhtsa", "recalls.by_vehicle"): [
                record(
                    "a",
                    "Recall A: ENGINE",
                    campaign="A",
                    component="ENGINE",
                    summary="may leak fuel and stall the pump",
                ),
                record(
                    "b",
                    "Recall B: FUEL PUMP",
                    campaign="B",
                    component="FUEL PUMP",
                    summary="may stall",
                ),
            ]
        }
    )
    rows = await collect(run, geo("recalls.by_vehicle", provider="nhtsa", demand=("fuel", "pump")))
    assert [row.fields["campaign"].value for row in rows] == ["B"]


async def test_one_named_place_prefers_the_populated_record():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("city", "Paraty", place_type="city", state="Rio de Janeiro"),
                record("district", "Paraty", place_type="district", state="Rio de Janeiro"),
                record("hamlet", "Paraty", place_type="locality", state="Minas Gerais"),
            ]
        }
    )
    rows = await collect(run, geo("places.search", target="Paraty", unique=True))
    assert [row.key for row in rows] == ["city"]


async def test_same_name_in_the_same_locale_cites_one_record_without_claiming_identity():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("a", "Falls", place_type="other", country="Iceland"),
                record("b", "Falls", place_type="other", country="Iceland"),
            ]
        }
    )
    rows = await collect(run, geo("places.search", target="Falls", unique=True))
    assert [row.key for row in rows] == ["a"]
    assert any("carry this name" in message for message, _ in run.notes)


async def test_same_name_in_different_regions_stays_a_choice():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("a", "Salem", place_type="city", address="Oregon, United States"),
                record("b", "Salem", place_type="city", address="Tamil Nadu, India"),
            ]
        }
    )
    rows = await collect(run, geo("places.search", target="Salem", unique=True))
    assert [row.key for row in rows] == ["a", "b"]
    assert all(fact.confidence == "candidate" for row in rows for fact in row.fields.values())


async def test_reverse_selection_keeps_the_record_nested_location():
    run = StubRun(
        {
            ("photon", "places.reverse"): [
                record(
                    "tower",
                    "Observation Deck",
                    street="Rue de la Tour",
                    postcode="75007",
                    city="Paris",
                ),
                record("street", "Rue de la Tour", street="Rue de la Tour"),
            ]
        }
    )
    route = geo(
        "places.reverse",
        target=None,
        fields=("street", "postcode", "city"),
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["tower"]
    assert rows[0].fields["postcode"].value == "75007"


async def test_a_place_no_record_names_is_reported_rather_than_padded():
    run = StubRun({("photon", "places.search"): [record("a", "Nantes", place_type="city")]})
    rows = await collect(run, geo("places.search", target="Rennes"))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True
