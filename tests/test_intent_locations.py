from __future__ import annotations

import asyncio
from datetime import date

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def validated(registry: ProviderRegistry, route: Route) -> Route:
    assert route is not None
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    return route


def only(route: Route):
    assert len(route.calls) == 1
    return route.calls[0]


def only_alternative(route: Route):
    assert len(route.alternatives) == 1
    return route.alternatives[0]


@pytest.mark.parametrize(
    ("question", "query", "unique"),
    [
        ("Where is Springfield, Illinois?", "Springfield, Illinois", False),
        ("locate the city of Heidelberg in Germany", "Heidelberg, Germany", False),
        ("What are the coordinates of the Eiffel Tower?", "Eiffel Tower", False),
        ("Which country is Tbilisi in?", "Tbilisi", True),
        ("Where is Paris?", "Paris", True),
    ],
)
def test_place_paraphrases_bind_to_photon(registry, question, query, unique):
    route = validated(registry, interpret(question))
    call = only(route)
    assert (call.provider, call.capability) == ("photon", "places.search")
    assert query in call.options["query"]
    assert route.subject and not route.unique if not unique else route.unique
    assert route.kind == "lookup" and route.scope


def test_place_alternatives_are_registered(registry):
    route = validated(registry, interpret("Where is Heidelberg, Germany?"))
    (alternative,) = route.alternatives
    assert (alternative.provider, alternative.capability) == ("openmeteo", "geocoding.search")
    assert alternative.options["name"] == "Heidelberg, Germany"


@pytest.mark.parametrize(
    ("question", "provider", "country", "postal_code"),
    [
        ("What city is ZIP code 02139 in?", "zippopotam", "US", "02139"),
        ("What place is postal code 75001 in France?", "zippopotam", "FR", "75001"),
    ],
)
def test_postal_lookup_preserves_code_and_country(
    registry, question, provider, country, postal_code
):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == (provider, "postal.lookup")
    assert call.options == {"country": country, "postal_code": postal_code}


def test_full_uk_postcode_uses_photon_because_zippopotam_is_prefix_only(registry):
    call = only(validated(registry, interpret("What city is SW1A 1AA in the UK?")))
    assert (call.provider, call.capability) == ("photon", "places.search")
    assert "SW1A 1AA" in call.options["query"] and "United Kingdom" in call.options["query"]


def test_ambiguous_postal_country_is_clarified(registry):
    route = validated(registry, interpret("What city is 90210 in?"))
    assert route.clarify and "country" in route.clarify
    assert not route.calls


def test_us_state_infers_country_for_a_zip(registry):
    call = only(validated(registry, interpret("What city is 90210 in California?")))
    assert call.options == {"country": "US", "postal_code": "90210"}


@pytest.mark.parametrize(
    ("question", "state", "city"),
    [
        ("What are the ZIP codes for Beverly Hills, California?", "CA", "Beverly Hills"),
        ("ZIP codes in Beverly Hills, CA", "CA", "Beverly Hills"),
        ("ZIP codes for Beverly Hills, CA 90210", "CA", "Beverly Hills"),
    ],
)
def test_us_city_to_postal_codes_maps_full_state_names(registry, question, state, city):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == ("zippopotam", "city.postal_codes")
    assert call.options == {"country": "US", "state": state, "city": city}


def test_us_city_postal_codes_without_state_is_clarified(registry):
    route = validated(registry, interpret("What are the ZIP codes for Beverly Hills?"))
    assert route.clarify and "state" in route.clarify


def test_non_us_city_postal_codes_use_geocoder(registry):
    call = only(validated(registry, interpret("What are the postal codes for Paris, France?")))
    assert (call.provider, call.capability) == ("openmeteo", "geocoding.search")
    assert call.options["name"] == "Paris, France"


@pytest.mark.parametrize(
    ("question", "name", "unique"),
    [
        ("What's the weather in Denver?", "Denver", True),
        ("Will it rain in Seattle tomorrow?", "Seattle", True),
        ("What's the weather like in Paris, France next week?", "Paris, France", False),
    ],
)
def test_weather_city_uses_geocoding_and_keeps_kind(registry, question, name, unique):
    route = validated(registry, interpret(question))
    call = only(route)
    assert (call.provider, call.capability) == ("openmeteo", "geocoding.search")
    assert call.options["name"] == name
    assert route.kind == "weather" and route.unique is unique


def test_weather_postal_keeps_weather_kind(registry):
    route = validated(registry, interpret("What's the weather at ZIP 02139?"))
    call = only(route)
    assert (call.provider, call.capability) == ("zippopotam", "postal.lookup")
    assert call.options["postal_code"] == "02139" and route.kind == "weather"


def test_weather_coordinates_call_forecast_directly(registry):
    route = validated(registry, interpret("Weather at 52.52, 13.405"))
    call = only(route)
    assert (call.provider, call.capability) == ("openmeteo", "forecast.get")
    assert call.options == {"latitude": 52.52, "longitude": 13.405}
    assert route.kind == "weather"


@pytest.mark.parametrize(
    "question",
    ["What's the weather?", "What's the weather in the Netherlands?", "Will it rain tomorrow?"],
)
def test_weather_without_a_city_is_clarified(registry, question):
    route = validated(registry, interpret(question))
    assert route.clarify and route.kind == "weather" and not route.calls


def test_reverse_geocoding(registry):
    call = only(validated(registry, interpret("What city is at 40.7128, -74.0060?")))
    assert (call.provider, call.capability) == ("photon", "places.reverse")
    assert call.options == {"latitude": 40.7128, "longitude": -74.006}


def test_reverse_geocoding_direction_letters(registry):
    call = only(validated(registry, interpret("Where is 51.5 N, 0.12 W?")))
    assert call.options == {"latitude": 51.5, "longitude": -0.12}


def test_invalid_coordinates_are_clarified(registry):
    route = validated(registry, interpret("What city is at latitude 120, longitude 200?"))
    assert route.clarify and "latitude" in route.clarify


def test_public_holidays_need_country_and_year(registry):
    call = only(validated(registry, interpret("What are the public holidays in Canada in 2025?")))
    assert (call.provider, call.capability) == ("nagerdate", "holidays.list")
    assert call.options == {"year": 2025, "country": "CA"}
    route = validated(registry, interpret("Public holidays in France"))
    assert route.clarify and "year" in route.clarify


def test_public_holidays_state_and_country_collision(registry):
    georgia = validated(registry, interpret("Public holidays in Georgia"))
    assert georgia.clarify and "country" in georgia.clarify.lower()
    california = validated(registry, interpret("Public holidays in California"))
    assert california.unsupported and "state" in california.unsupported
    england = validated(registry, interpret("Public holidays in England"))
    assert england.unsupported and "country" in england.unsupported


def test_public_holidays_current_year_for_a_named_date(registry):
    route = validated(registry, interpret("Is July 4 a public holiday in the US?"))
    call = only(route)
    assert call.options == {"year": date.today().year, "country": "US"}


def test_public_holidays_supports_two_countries(registry):
    route = validated(registry, interpret("Public holidays in the US and Canada in 2025"))
    assert {(call.options["country"], call.options["year"]) for call in route.calls} == {
        ("US", 2025),
        ("CA", 2025),
    }


def test_vin_decode_normalizes_case(registry):
    call = only(validated(registry, interpret("What car is VIN 1hgcm82633a004352?")))
    assert (call.provider, call.capability) == ("nhtsa", "vehicles.decode_vin")
    assert call.options == {"vin": "1HGCM82633A004352"}


def test_vin_without_a_value_is_clarified(registry):
    route = validated(registry, interpret("Decode VIN"))
    assert route.clarify and "VIN" in route.clarify


@pytest.mark.parametrize(
    ("question", "make", "model", "year"),
    [
        ("Are there recalls for a 2018 Honda Civic?", "Honda", "Civic", 2018),
        ("2019 Ford F-150 recalls", "Ford", "F-150", 2019),
        ("recalls on my 2020 Toyota Camry", "Toyota", "Camry", 2020),
    ],
)
def test_vehicle_recalls_parse_make_model_year(registry, question, make, model, year):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == ("nhtsa", "recalls.by_vehicle")
    assert call.options["make"] == make
    assert call.options["model"] == model
    assert call.options["model_year"] == year


def test_vehicle_recalls_with_missing_inputs_are_clarified(registry):
    route = validated(registry, interpret("Recalls for Honda"))
    assert route.clarify and "year" in route.clarify
    route = validated(registry, interpret("Recalls for 2018 Honda"))
    assert route.clarify and "model" in route.clarify


def test_vehicle_recall_aggregate_is_unsupported(registry):
    route = validated(registry, interpret("How many vehicle recalls were there in 2019?"))
    assert route.unsupported and "make" in route.unsupported


def test_london_modes(registry):
    tube = only(validated(registry, interpret("Is the London Underground running normally?")))
    assert (tube.provider, tube.capability) == ("tfl", "lines.status")
    assert tube.options == {"mode": "tube"}
    route = validated(registry, interpret("Status of the DLR and Elizabeth line"))
    assert {call.options["mode"] for call in route.calls} == {"dlr", "elizabeth-line"}


def test_london_bike_points(registry):
    call = only(validated(registry, interpret("Santander Cycles docking points near Waterloo")))
    assert (call.provider, call.capability) == ("tfl", "bikepoints.search")
    assert call.options["query"] == "Waterloo"


@pytest.mark.parametrize(
    ("question", "query", "country"),
    [
        ("Bike sharing networks in France", "FR", "FR"),
        ("Bike share networks in Paris", "Paris", None),
    ],
)
def test_bike_sharing(registry, question, query, country):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == ("citybikes", "networks.search")
    assert call.options["query"] == query
    assert call.options.get("country") == country


def test_swiss_rail_stations(registry):
    call = only(validated(registry, interpret("Find train stations in Bern")))
    assert (call.provider, call.capability) == ("swiss-transport", "locations.search")
    assert call.options["query"] == "Bern"


def test_non_swiss_rail_stations_are_unsupported(registry):
    route = validated(registry, interpret("Train stations in Berlin"))
    assert route.unsupported and "Switzerland" in route.unsupported


def test_mbta_route_parsing(registry):
    call = only(validated(registry, interpret("Where are the Red Line trains in Boston?")))
    assert (call.provider, call.capability) == ("mbta", "vehicles.by_route")
    assert call.options["route"] == "Red"
    call = only(validated(registry, interpret("MBTA route 39 vehicles")))
    assert call.options["route"] == "39"


def test_limit_and_unique_are_separate_from_filter_options(registry):
    route = validated(registry, interpret("List the top 3 bike share networks in Berlin"))
    assert route.limit == 3
    assert only(route).options["limit"] == 3
    route = validated(registry, interpret("Where is Paris?"))
    assert route.unique is True and route.subject == "Paris"


@pytest.mark.parametrize(
    "question",
    [
        "Where is my package?",
        "Where is the best pizza in Chicago?",
        "What was the GDP of France in 1990?",
        "Where is the licensee address for the liquor license?",
        "What is the price of a VIN check?",
        "Find a job as a train driver",
        "What is the capital of France?",
        "When is the next board meeting?",
        "How many cars were sold last year?",
        "Where is the nearest ATM?",
    ],
)
def test_unrelated_or_underspecified_requests(registry, question):
    result = interpret(question)
    if result is not None:
        assert result.clarify or result.unsupported
        validated(registry, result)


def test_representative_routes_validate_against_the_registry(registry):
    questions = [
        "Where is Springfield, Illinois?",
        "What city is ZIP code 02139 in?",
        "What place is postal code 75001 in France?",
        "What city is SW1A 1AA in the UK?",
        "What are the ZIP codes for Beverly Hills, California?",
        "What are the postal codes for Paris, France?",
        "What's the weather in Denver?",
        "What's the weather at ZIP 02139?",
        "Weather at 52.52, 13.405",
        "What city is at 40.7128, -74.0060?",
        "What are the public holidays in Canada in 2025?",
        "Decode VIN 1HGCM82633A004352",
        "Are there recalls for a 2018 Honda Civic?",
        "Is the London Underground running normally?",
        "Santander Cycles docking points near Waterloo",
        "Bike sharing networks in France",
        "Find train stations in Bern",
        "Where are the Red Line trains in Boston?",
    ]
    for question in questions:
        validated(registry, interpret(question))


@pytest.mark.parametrize(
    "question",
    [
        "What holidays are in Canada in 2025?",
        "Canada holidays 2025",
        "What holidays does Canada have in 2025?",
        "Holiday schedule for Canada in 2025",
    ],
)
def test_holiday_paraphrases_do_not_require_the_word_public(registry, question):
    call = only(validated(registry, interpret(question)))
    assert call.options == {"year": 2025, "country": "CA"}


def test_rail_without_a_city_is_a_clarification_not_an_unsupported_coverage_gap(registry):
    route = validated(registry, interpret("Find train stations"))
    assert route.clarify and "city or station" in route.clarify
    assert not route.calls


def test_georgia_postal_collision_resolves_only_with_an_explicit_state_or_country(registry):
    vague = validated(registry, interpret("What city is 30060 in Georgia?"))
    assert vague.clarify and "country" in vague.clarify
    american = only(validated(registry, interpret("What city is 30060 in Georgia, USA?")))
    assert american.options == {"country": "US", "postal_code": "30060"}
    georgian = only(validated(registry, interpret("What city is 30060 in the country of Georgia?")))
    assert georgian.provider == "photon"


def test_street_address_to_postal_code_is_unsupported(registry):
    route = validated(registry, interpret("What is the postal code for 10 Downing Street?"))
    assert route.unsupported and "street-address" in route.unsupported


def test_weather_alerts_use_nws_area(registry):
    route = validated(registry, interpret("Are there weather alerts in California right now?"))
    call = only(route)
    assert (call.provider, call.capability) == ("nws", "alerts.active")
    assert call.options == {"area": "CA"} and route.kind == "weather"


def test_bare_vin_is_decoded(registry):
    call = only(validated(registry, interpret("1HGCM82633A004352")))
    assert (call.provider, call.capability) == ("nhtsa", "vehicles.decode_vin")
    assert call.options == {"vin": "1HGCM82633A004352"}


def test_component_words_are_not_part_of_the_model(registry):
    call = only(validated(registry, interpret("2018 Honda Civic airbag recall")))
    assert call.options["model"] == "Civic"


@pytest.mark.parametrize(
    "question",
    [
        "Find cities within 50 km of Paris",
        "What's the weather within 10 miles of Denver?",
        "Find train stations within 5 km of Bern",
        "Bike sharing within 3 km of Paris",
    ],
)
def test_explicit_radius_is_not_silently_dropped(registry, question):
    route = validated(registry, interpret(question))
    assert route.unsupported and "radius" in route.unsupported


@pytest.mark.parametrize(
    ("question", "target", "region"),
    [
        ("How do I get the geographic coordinates of Toulouse, France?", "Toulouse", "France"),
        ("What's the latitude and longitude of Perth, Australia?", "Perth", "Australia"),
        ("I need the latitude and longitude of Wellington, New Zealand", "Wellington",
         "New Zealand"),
        ("Give me the coordinates of Cape Town, South Africa", "Cape Town", "South Africa"),
    ],
)
def test_coordinate_requests_for_a_settlement_use_the_geocoder(
    registry, question, target, region
):
    route = validated(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == target and route.region == region
    call = only(route)
    assert (call.provider, call.capability) == ("openmeteo", "geocoding.search")
    assert call.options["name"] == f"{target}, {region}"
    assert only_alternative(route).provider == "photon"


def test_a_location_request_for_a_city_still_uses_the_map_index(registry):
    call = only(validated(registry, interpret("What's the location of Bilbao, Spain?")))
    assert (call.provider, call.capability) == ("photon", "places.search")
    assert call.options["query"] == "Bilbao, Spain"


def test_descriptive_appositive_is_not_part_of_the_place_name(registry):
    route = validated(
        registry,
        interpret(
            "What are the coordinates of the Sagrada Família, the unfinished basilica in "
            "Barcelona?"
        ),
    )
    assert isinstance(route, PlaceRoute) and route.target == "Sagrada Família"
    call = only(route)
    assert (call.provider, call.capability) == ("photon", "places.search")
    assert "Sagrada Família" in call.options["query"]
    assert "basilica" not in call.options["query"]


def test_a_country_named_in_an_appositive_is_kept_as_a_qualifier(registry):
    route = validated(
        registry, interpret("What are the coordinates of Reykjavik, the capital of Iceland?")
    )
    assert isinstance(route, PlaceRoute) and route.region == "Iceland"
    assert only(route).options["name"] == "Reykjavik, Iceland"


def test_spelled_out_compass_directions_reverse_geocode(registry):
    call = only(validated(registry, interpret("Which city is at 35.6895 north, 139.6917 east?")))
    assert (call.provider, call.capability) == ("photon", "places.reverse")
    assert call.options == {"latitude": 35.6895, "longitude": 139.6917}


def test_postal_codes_that_serve_a_city_are_listed_by_city(registry):
    route = validated(
        registry, interpret("List the first five ZIP codes that serve Ann Arbor, Michigan.")
    )
    call = only(route)
    assert (call.provider, call.capability) == ("zippopotam", "city.postal_codes")
    assert call.options == {"country": "US", "state": "MI", "city": "Ann Arbor"}
    assert route.limit == 5


def test_plural_postal_codes_without_a_code_never_ask_for_one(registry):
    route = interpret("Which ZIP codes belong to a city named Springfield?")
    if route is not None:
        assert not route.clarify or "Which postal code in" not in route.clarify
        validated(registry, route)


def test_weather_words_are_not_mistaken_for_a_media_show(registry):
    route = validated(registry, interpret("Show me the temperature in Denver tomorrow"))
    assert route.kind == "weather"


@pytest.mark.parametrize(
    ("question", "make", "model", "year"),
    [
        (
            "Does the 2019 Kia Sorento have any US safety recalls? Include the campaign numbers.",
            "Kia",
            "Sorento",
            2019,
        ),
        (
            "List the recalls filed for a 2021 Subaru Outback with the rear camera problem.",
            "Subaru",
            "Outback",
            2021,
        ),
        (
            "Show me any 2017 Mazda 3 recalls reported in the United States.",
            "Mazda",
            "3",
            2017,
        ),
    ],
)
def test_recall_model_stops_at_the_end_of_the_badge(registry, question, make, model, year):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == ("nhtsa", "recalls.by_vehicle")
    assert call.options["make"] == make and call.options["model"] == model
    assert call.options["model_year"] == year


@pytest.mark.parametrize(
    ("question", "query"),
    [
        (
            "What are the latitude and longitude of Zürich HB, the main railway station in Zurich?",
            "Zürich HB",
        ),
        ("Where is the main railway station of Bern located? I need its coordinates.", "Bern"),
        ("Give me the coordinates of the Basel SBB railway station.", "Basel SBB"),
    ],
)
def test_swiss_station_questions_send_only_the_station_name(registry, question, query):
    route = validated(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == query
    call = only(route)
    assert (call.provider, call.capability) == ("swiss-transport", "locations.search")
    assert call.options["query"] == query


@pytest.mark.parametrize(
    ("question", "query", "country"),
    [
        (
            "Which bike-share network serves New York City, and in which state is it listed?",
            "New York",
            None,
        ),
        ("Is there a public bike-share system operating in Freiburg, Germany?", "Freiburg", "DE"),
        ("Which five German cities are listed for the Call-A-Bike bike-share system?",
         "Call-A-Bike", "DE"),
    ],
)
def test_bike_questions_send_the_place_or_the_named_system(registry, question, query, country):
    call = only(validated(registry, interpret(question)))
    assert (call.provider, call.capability) == ("citybikes", "networks.search")
    assert call.options["query"] == query
    assert call.options.get("country") == country


def test_weather_follow_up_keeps_the_postal_lookup_and_the_kind(registry):
    route = validated(
        registry,
        interpret(
            "Look up US ZIP 15213 for me: which city is it in, and what temperature "
            "does the weather record show there in Celsius?"
        ),
    )
    call = only(route)
    assert (call.provider, call.capability) == ("zippopotam", "postal.lookup")
    assert route.kind == "weather" and call.options["postal_code"] == "15213"
