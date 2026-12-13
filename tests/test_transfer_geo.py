"""Place, station, network and recall questions that name their subject indirectly.

Every entity here is invented or unrelated to an evaluation example. The cases cover the
proper-noun reader shared by the rail, bike-share and place routes, partial postal codes,
a recall's subject stated after a verb, and the directory lookups that depend on a second
source to identify a city (local spelling) or to separate two same-named places.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import Route, call
from pergamon.intents.locations import interpret, mentions, named_subject
from pergamon.mappers_web import wikidata_entities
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


def validated(registry: ProviderRegistry, question: str) -> PlaceRoute | Route:
    route = interpret(question)
    assert route is not None
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    return route


def first(route: Route) -> RecordCall:
    assert route.calls
    return route.calls[0]


# The proper-noun reader.
def test_mentions_separate_names_from_countries_regions_and_sources():
    found = mentions("What is the code of Switzerland's Altbrunn station that CityBikes lists?")
    assert [(m.text, m.kind, m.possessive) for m in found] == [
        ("Switzerland", "country", True),
        ("Altbrunn", "name", False),
        ("CityBikes", "source", False),
    ]


def test_a_name_after_a_comma_qualifies_the_name_before_it():
    subject = named_subject("Where is Wexmoor, Tasmania on the map?")
    assert subject is not None
    name, qualifiers = subject
    assert name == "Wexmoor"
    assert [(q.text, q.after_comma) for q in qualifiers] == [("Tasmania", True)]


def test_a_compass_prefix_does_not_hide_a_state():
    found = mentions("Which ZIP code does the West Kansas town of Tolliver use?")
    assert [(m.text, m.kind, m.code) for m in found] == [
        ("West Kansas", "state", "KS"),
        ("Tolliver", "name", None),
    ]


def test_a_lone_country_is_the_subject_only_when_nothing_else_is_named():
    assert named_subject("Where is Chile?") == ("Chile", ())
    assert named_subject("Where is Chile?", lone=False) is None


# Rail stations: a country possessive or clause is not part of the station name.
@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("What is the station code of Switzerland's Altbrunn railway station?", "Altbrunn"),
        ("At what latitude is the Bergdorf station in Switzerland?", "Bergdorf"),
        (
            "What identifier does Swiss public-transport data assign to Seeblick station, "
            "and where is it?",
            "Seeblick",
        ),
    ],
)
def test_rail_questions_search_the_station_name_alone(registry, question, query):
    item = first(validated(registry, question))
    assert (item.provider, item.capability) == ("swiss-transport", "locations.search")
    assert item.options["query"] == query


# Bike-share: possessives, the directory's own name, and lowercase operator names.
def test_a_possessive_city_is_searched_without_the_possessive(registry):
    route = validated(registry, "What is Zandvik's bike-share system called?")
    assert first(route).options["query"] == "Zandvik"


def test_the_directory_named_in_a_question_is_not_a_network(registry):
    route = validated(
        registry, "Which identifier does CityBikes use for the Norrvik city bike network?"
    )
    assert first(route).options["query"] == "Norrvik"
    assert isinstance(route, PlaceRoute) and not route.exact_name


def test_a_lowercase_operator_name_must_match_a_record_exactly(registry):
    route = validated(
        registry, "In which city does the rivabikes bike-share network operate?"
    )
    assert isinstance(route, PlaceRoute)
    assert first(route).options["query"] == "rivabikes"
    assert route.exact_name


def test_generic_modifiers_do_not_become_operator_names(registry):
    route = validated(registry, "Which public bike-share network serves Lindau, Germany?")
    assert isinstance(route, PlaceRoute)
    assert first(route).options["query"] == "Lindau"
    assert not route.exact_name


def test_a_city_with_a_country_discloses_the_map_lookup_that_identifies_it(registry):
    route = validated(
        registry, "What is the name of the bike-share network serving Lindau, Germany?"
    )
    assert [(c.provider, c.capability) for c in route.alternatives] == [
        ("photon", "places.search")
    ]
    assert route.alternatives[0].options["query"] == "Lindau, Germany"


# Places: the stated name carries its qualifier; pronouns point back to it.
def test_a_possessive_country_and_department_qualify_the_city(registry):
    route = validated(
        registry, "What are the coordinates of the city of Quillaroca in Peru's Ayllu Department?"
    )
    assert isinstance(route, PlaceRoute)
    item = first(route)
    assert (item.provider, item.options["name"]) == ("openmeteo", "Quillaroca, Peru")
    assert route.qualifiers == ("Ayllu Department",)


def test_a_comma_qualified_city_is_read_from_the_geocoder(registry):
    route = validated(registry, "Where is Wexmoor, Tasmania located in latitude and longitude?")
    item = first(route)
    assert (item.provider, item.options["name"]) == ("openmeteo", "Wexmoor, Tasmania")


def test_the_city_points_back_to_the_capital_the_question_names(registry):
    route = validated(
        registry,
        "Which region of Chile contains its capital Valdoro, and where is the city located?",
    )
    assert isinstance(route, PlaceRoute)
    item = first(route)
    assert (item.provider, item.options["name"]) == ("openmeteo", "Valdoro, Chile")
    assert route.target == "Valdoro"


def test_a_country_capital_is_read_from_the_registry_not_the_country_record(registry):
    route = validated(registry, "What are the latitude and longitude of Chile's capital city?")
    assert isinstance(route, PlaceRoute)
    assert (route.capital_of, route.capital_code) == ("Chile", "CL")
    assert [(c.provider, c.capability) for c in route.calls] == [("wikidata", "entities.search")]
    assert [c.provider for c in route.alternatives] == ["openmeteo"]


def test_a_region_whose_capital_is_asked_needs_a_city_named(registry):
    route = interpret("What are the coordinates of Texas's capital?")
    assert route is not None and route.clarify and not route.calls
    assert "capital of Texas" in route.clarify


def test_a_clean_comma_qualified_name_is_left_alone(registry):
    route = validated(registry, "Where is Springfield, Illinois?")
    assert first(route).options["query"] == "Springfield, Illinois"


# Postal areas: partial codes the publisher keys, never invented from a place name.
def test_a_uk_postcode_district_is_looked_up_by_outward_code(registry):
    route = validated(registry, "Which place does the UK postcode district ZZ9 refer to?")
    item = first(route)
    assert (item.provider, item.capability) == ("zippopotam", "postal.lookup")
    assert item.options == {"country": "GB", "postal_code": "ZZ9"}


def test_a_canadian_postal_district_is_looked_up_by_forward_sortation_area(registry):
    route = validated(registry, "What area does the Canadian postal district X0X cover?")
    item = first(route)
    assert item.options == {"country": "CA", "postal_code": "X0X"}


def test_a_partial_code_needs_a_postal_word(registry):
    route = interpret("Is the UK sales team in ZZ9 today?")
    assert route is None or not any(c.provider == "zippopotam" for c in route.calls)


def test_a_town_named_beside_a_state_is_asked_of_the_postal_publisher(registry):
    route = validated(registry, "Which ZIP code does the West Kansas town of Tolliver use?")
    item = first(route)
    assert (item.provider, item.capability) == ("zippopotam", "city.postal_codes")
    assert item.options == {"country": "US", "state": "KS", "city": "Tolliver"}


def test_two_names_are_not_guessed_into_a_postal_lookup(registry):
    route = interpret("Which ZIP code is shared by Tolliver and Brandt?")
    assert route is not None and not route.calls


# Recalls: the part or fault after "covered", "addressed" or "involves" is the concern.
@pytest.mark.parametrize(
    ("question", "demand"),
    [
        (
            "Which recall campaign covered the headlamp wiring of the 2012 Toyota Corolla, "
            "and when did it start?",
            ("headlamp", "wiring"),
        ),
        (
            "What recall addressed the seat belt buckle on the 2011 Ford Fiesta?",
            ("seat", "belt", "buckle"),
        ),
        ("Which recalls cover the 2012 Toyota Corolla?", ()),
    ],
)
def test_the_recall_concern_ends_at_the_vehicle(registry, question, demand):
    route = validated(registry, question)
    assert isinstance(route, PlaceRoute)
    assert route.demand == demand


# Selection, with stubbed sources.
def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="place", title=title, facts=facts)


class StubRun:
    """Pages keyed by provider, language and query, so one lookup can answer in two ways."""

    def __init__(self, pages: dict[tuple[str, str, str], list[Record]]):
        self.pages = pages
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []
        self.remaining = 20
        self.calls: list[RecordCall] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read(
        self, item: RecordCall, size: int = 10, *, columns: tuple[str, ...] = (), **_: object
    ) -> list[Pick]:
        self.calls.append(item)
        key = (
            item.provider,
            str(item.options.get("language", "")),
            str(item.options.get("query", item.options.get("name", ""))),
        )
        return [Pick(0, row) for row in self.pages.get(key, [])][:size]

    async def read_many(
        self, items: list[RecordCall], size: int, *, columns: tuple[str, ...] = (), **_: object
    ) -> list[list[Pick]]:
        return [await self.read(item, size, columns=columns) for item in items]


def map_city(title: str, key: str, country: str = "de") -> Record:
    return Record(
        id=f"photon:osm/relation/{key}",
        kind="place",
        title=title,
        identifiers={"osm_type": "R", "osm_id": key},
        facts={
            "place_type": "city",
            "country_code": country,
            "address": "Deutschland",
            "latitude": 50.5,
            "longitude": 9.5,
        },
    )


def bike_route() -> PlaceRoute:
    return PlaceRoute(
        calls=[call("citybikes", "networks.search", query="Newtown", country="DE", limit=50)],
        alternatives=[call("photon", "places.search", query="Newtown, Germany", limit=5)],
        target="Newtown",
        country_name="Germany",
        fields=("city", "country"),
    )


async def test_a_city_the_directory_spells_locally_is_found_through_one_map_object():
    network = record(
        "citybikes:network:neustadt-rad",
        "Neustadt Rad",
        address="Neustadt, DE",
        city="Neustadt",
        country="DE",
        latitude=50.4,
        longitude=9.4,
    )
    run = StubRun(
        {
            ("photon", "", "Newtown, Germany"): [map_city("Neustadt", "77")],
            ("photon", "en", "Newtown, Germany"): [map_city("Newtown", "77")],
            ("citybikes", "", "Neustadt"): [network],
        }
    )
    rows = await collect(run, bike_route())
    assert [row.key for row in rows] == ["citybikes:network:neustadt-rad"]
    row = rows[0]
    # The directory's own point and the map's city point stay separate and unmerged.
    assert row.fields["latitude"].value == 50.4
    assert row.fields["map_latitude"].value == 50.5
    assert row.links["map_point"].status == "unresolved"
    assert any("'Neustadt'" in message for message, _ in run.notes)


async def test_two_map_places_with_the_name_never_pick_a_local_spelling():
    run = StubRun(
        {
            ("photon", "en", "Newtown, Germany"): [
                map_city("Newtown", "77"),
                map_city("Newtown", "78"),
            ],
            ("photon", "", "Newtown, Germany"): [
                map_city("Neustadt", "77"),
                map_city("Altstadt", "78"),
            ],
        }
    )
    assert await collect(run, bike_route()) == []
    assert any(incomplete for _, incomplete in run.notes)
    assert not any(
        c.provider == "citybikes" and c.options["query"] == "Neustadt" for c in run.calls
    )


async def test_a_map_lookup_never_becomes_the_answer_to_a_network_question():
    run = StubRun({("photon", "", "Newtown, Germany"): [map_city("Newtown", "77")]})
    assert await collect(run, bike_route()) == []


async def test_an_operator_guessed_from_word_order_needs_the_exact_name():
    near = record("citybikes:network:rivabikes-plus", "Rivabikes Plus", city="Riva")
    exact = record("citybikes:network:rivabikes", "rivabikes", city="Riva")
    route = PlaceRoute(
        calls=[call("citybikes", "networks.search", query="rivabikes")],
        target="rivabikes",
        exact_name=True,
    )
    run = StubRun({("citybikes", "", "rivabikes"): [near, exact]})
    assert [row.key for row in await collect(run, route)] == ["citybikes:network:rivabikes"]
    only_near = StubRun({("citybikes", "", "rivabikes"): [near]})
    assert await collect(only_near, route) == []


async def test_a_record_that_states_the_finer_qualifier_is_preferred():
    here = record("a", "Quillaroca", address="Quillaroca, Ayllu Department, Peru", latitude=1.0)
    there = record("b", "Quillaroca", address="Quillaroca, Other Department, Peru", latitude=2.0)
    route = PlaceRoute(
        calls=[call("openmeteo", "geocoding.search", name="Quillaroca, Peru")],
        target="Quillaroca",
        qualifiers=("Ayllu Department",),
    )
    run = StubRun({("openmeteo", "", "Quillaroca, Peru"): [there, here]})
    assert [row.key for row in await collect(run, route)] == ["a"]


async def test_an_unstated_qualifier_is_reported_without_discarding_the_match():
    only = record("a", "Quillaroca", address="Quillaroca, Other Department, Peru", latitude=2.0)
    route = PlaceRoute(
        calls=[call("openmeteo", "geocoding.search", name="Quillaroca, Peru")],
        target="Quillaroca",
        qualifiers=("Ayllu Department",),
    )
    run = StubRun({("openmeteo", "", "Quillaroca, Peru"): [only]})
    assert [row.key for row in await collect(run, route)] == ["a"]
    assert any("Ayllu Department" in message for message, _ in run.notes)


# Capital cities: a registry states the relation, a gazetteer locates the city.
def statement(value: object, *, rank: str = "normal", **qualifiers: str) -> dict[str, object]:
    return {
        "rank": rank,
        "mainsnak": {"datavalue": {"value": value}},
        "qualifiers": {
            prop: [{"datavalue": {"value": {"time": day}}}] for prop, day in qualifiers.items()
        },
    }


def city(identifier: str) -> dict[str, object]:
    return {"entity-type": "item", "id": identifier}


def identifiers(**claims: list[dict[str, object]]) -> dict[str, str]:
    entity = {"id": "Q1", "labels": {"en": {"value": "Land"}}, "claims": claims}
    data = {"entity": entity}
    return dict(wikidata_entities("wikidata", "entities.get", data, {})[0].identifiers)


def test_one_current_capital_and_the_country_code_become_identifiers():
    found = identifiers(P297=[statement("ZL")], P36=[statement(city("Q50"))])
    assert found == {"wikidata": "Q1", "country_iso2": "ZL", "capital_wikidata": "Q50"}


def test_an_ended_capital_does_not_stand_but_the_current_one_does():
    found = identifiers(
        P297=[statement("ZL")],
        P36=[
            statement(city("Q50"), P580="+1900-01-01T00:00:00Z", P582="+1950-01-01T00:00:00Z"),
            statement(city("Q51"), P580="+1950-01-01T00:00:00Z"),
        ],
    )
    assert found["capital_wikidata"] == "Q51"


def test_a_capital_of_unknown_end_and_a_future_start_do_not_stand():
    found = identifiers(
        P297=[statement("ZL")],
        P36=[
            {
                "rank": "normal",
                "mainsnak": {"datavalue": {"value": city("Q50")}},
                "qualifiers": {"P582": [{"snaktype": "somevalue"}]},
            },
            statement(city("Q51"), P580="+2999-01-01T00:00:00Z"),
        ],
    )
    assert "capital_wikidata" not in found


def test_a_deprecated_statement_is_ignored_and_a_preferred_one_outranks():
    found = identifiers(
        P297=[statement("ZL")],
        P36=[
            statement(city("Q50"), rank="deprecated"),
            statement(city("Q51")),
            statement(city("Q52"), rank="preferred"),
        ],
    )
    assert found["capital_wikidata"] == "Q52"


def test_several_current_capitals_leave_none_to_confirm():
    found = identifiers(
        P297=[statement("ZL")], P36=[statement(city("Q50")), statement(city("Q51"))]
    )
    assert found == {"wikidata": "Q1", "country_iso2": "ZL"}


def test_a_qualified_capital_is_contested_and_leaves_none_to_confirm():
    contested = statement(city("Q50"), rank="preferred", P580="+1900-01-01T00:00:00Z")
    contested["qualifiers"]["P459"] = [{"datavalue": {"value": city("Q9")}}]  # type: ignore[index]
    assert "capital_wikidata" not in identifiers(P297=[statement("ZL")], P36=[contested])


def test_a_qualifier_on_the_country_code_does_not_hide_it():
    code = statement("ZL")
    code["qualifiers"] = {"P138": [{"datavalue": {"value": city("Q9")}}]}
    assert identifiers(P297=[code])["country_iso2"] == "ZL"


def test_a_capital_needs_a_single_country_code_to_be_offered():
    found = identifiers(P297=[statement("ZL"), statement("ZM")], P36=[statement(city("Q50"))])
    assert found == {"wikidata": "Q1"}


def entity(key: str, title: str, **ids: str) -> Record:
    return Record(
        id=f"wikidata:{key}",
        kind="entity",
        title=title,
        identifiers={"wikidata": key, **ids},
        facts={},
    )


class CapitalRun(StubRun):
    def __init__(self, pages: dict[tuple[str, str, str], list[Record]]):
        super().__init__(pages)

    async def read(
        self, item: RecordCall, size: int = 10, *, columns: tuple[str, ...] = (), **_: object
    ) -> list[Pick]:
        self.calls.append(item)
        options = item.options
        subject = options.get("id", options.get("name", options.get("query", "")))
        key = (item.provider, item.capability, str(subject))
        return [Pick(len(self.calls), row) for row in self.pages.get(key, [])][:size]


def capital_route() -> PlaceRoute:
    return PlaceRoute(
        calls=[call("wikidata", "entities.search", query="Zeland", limit=5, language="en")],
        alternatives=[call("openmeteo", "geocoding.search", name="Zeland", count=10)],
        capital_of="Zeland",
        capital_code="ZL",
    )


def capital_pages(**changes: list[Record]) -> dict[tuple[str, str, str], list[Record]]:
    pages = {
        ("wikidata", "entities.search", "Zeland"): [
            entity("Q7", "Zeland, Austria"),
            entity("Q1", "Zeland"),
        ],
        ("wikidata", "entities.get", "Q7"): [entity("Q7", "Zeland, Austria")],
        ("wikidata", "entities.get", "Q1"): [
            entity("Q1", "Zeland", country_iso2="ZL", capital_wikidata="Q50")
        ],
        ("wikidata", "entities.get", "Q50"): [entity("Q50", "Hafenburg")],
        ("openmeteo", "geocoding.search", "Hafenburg, Zeland"): [
            Record(
                id="openmeteo:1",
                kind="place",
                title="Hafenburg",
                facts={"country_code": "ZL", "place_type": "PPLC", "latitude": 1.5},
            )
        ],
    }
    pages.update({("openmeteo", "geocoding.search", k): v for k, v in changes.items()})
    return pages


async def test_a_capital_is_cited_through_the_country_the_registry_city_and_the_gazetteer():
    run = CapitalRun(capital_pages())
    rows = await collect(run, capital_route())
    assert [row.key for row in rows] == ["openmeteo:1"]
    row = rows[0]
    assert row.fields["capital_of"].value == "Zeland"
    assert row.fields["country_iso2"].value == "ZL"
    assert row.fields["capital_wikidata"].value == "Q50"
    assert row.fields["latitude"].value == 1.5
    assert row.links["capital_chain"].status == "match"
    # Each step cites its own source read.
    assert len({row.fields[k].source for k in ("capital_of", "capital_label", "title")}) == 3


async def test_an_entity_with_another_country_code_is_not_the_country():
    pages = capital_pages()
    pages[("wikidata", "entities.get", "Q1")] = [
        entity("Q1", "Zeland", country_iso2="ZQ", capital_wikidata="Q50")
    ]
    run = CapitalRun(pages)
    assert await collect(run, capital_route()) == []
    assert any("ISO code ZL" in message and inc for message, inc in run.notes)


async def test_a_country_without_exactly_one_current_capital_is_unconfirmed():
    pages = capital_pages()
    pages[("wikidata", "entities.get", "Q1")] = [entity("Q1", "Zeland", country_iso2="ZL")]
    run = CapitalRun(pages)
    assert await collect(run, capital_route()) == []
    assert any("does not state exactly one" in message for message, _ in run.notes)
    assert not any(c.provider == "openmeteo" for c in run.calls)


async def test_a_gazetteer_place_in_another_country_is_not_the_capital():
    elsewhere = Record(
        id="openmeteo:2",
        kind="place",
        title="Hafenburg",
        facts={"country_code": "ZQ", "place_type": "PPLC"},
    )
    pages = capital_pages(**{"Hafenburg, Zeland": [elsewhere], "Hafenburg": [elsewhere]})
    run = CapitalRun(pages)
    assert await collect(run, capital_route()) == []
    assert any("No gazetteer places" in message for message, _ in run.notes)


async def test_two_capital_class_places_with_the_name_are_not_guessed():
    twin = Record(
        id="openmeteo:3",
        kind="place",
        title="Hafenburg",
        facts={"country_code": "ZL", "place_type": "PPLC"},
    )
    pages = capital_pages()
    pages[("openmeteo", "geocoding.search", "Hafenburg, Zeland")].append(twin)
    run = CapitalRun(pages)
    assert await collect(run, capital_route()) == []
    assert any("Several gazetteer places" in message for message, _ in run.notes)


async def test_a_single_place_without_the_capital_class_is_reported_as_unresolved():
    plain = Record(
        id="openmeteo:4",
        kind="place",
        title="Hafenburg",
        facts={"country_code": "ZL", "place_type": "PPL", "latitude": 2.5},
    )
    run = CapitalRun(capital_pages(**{"Hafenburg, Zeland": [plain]}))
    rows = await collect(run, capital_route())
    assert [row.links["capital_chain"].status for row in rows] == ["unresolved"]
