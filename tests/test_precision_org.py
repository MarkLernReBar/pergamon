"""Qualifiers around a registrant's name must not change which registrant is searched.

Every name below is invented. The cases cover a jurisdiction joined to the name by "for", a
state code that follows a city sharing its word with a state, a state written before a
possessive entity word, a register named beside a charity, and a place after a name that
itself ends in a country word.
"""

from __future__ import annotations

import pytest

from pergamon.intent import interpret as route_question
from pergamon.intents.organizations import _us_state


def searched(question: str) -> dict:
    route = route_question(question)
    assert route is not None and route.calls, route
    return {"provider": route.calls[0].provider, **route.calls[0].options}


@pytest.mark.parametrize(
    ("question", "provider", "option", "name"),
    [
        (
            "Which organisation number is registered in Norway for Tindravik Maritime ASA?",
            "brreg-enhetsregisteret",
            "name",
            "Tindravik Maritime ASA",
        ),
        (
            "What SIREN is registered in France for Marvelle Industries SA?",
            "fr-recherche-entreprises",
            "query",
            "Marvelle Industries SA",
        ),
    ],
)
def test_a_jurisdiction_joined_by_for_is_not_part_of_the_name(question, provider, option, name):
    assert searched(question) == {"provider": provider, option: name}


@pytest.mark.parametrize(
    ("question", "state"),
    [
        ("Which EIN is on file for Harbourgate Arts Council, a nonprofit in Washington, DC?", "DC"),
        ("What is the EIN of Harbourgate Arts Council, a nonprofit in Washington, D.C.?", "DC"),
        ("What is the EIN of Brightwell Trust, the charity in Kansas City, MO?", "MO"),
        ("What is the EIN of Brightwell Trust, the charity in Seattle, Washington?", "WA"),
        ("What is the EIN of Brightwell Trust, the charity in Washington?", "WA"),
        ("What is the EIN of Brightwell Trust, the nonprofit in Georgia, US?", "GA"),
    ],
)
def test_a_state_named_city_takes_the_state_code_written_after_it(question, state):
    assert _us_state(question) == state


def test_the_district_of_columbia_is_searched_as_its_own_state():
    assert searched(
        "Which EIN and NTEE code are on file for Harbourgate Arts Council, the Washington, DC "
        "nonprofit?"
    )["state"] == "DC"


def test_a_state_before_a_possessive_tax_exempt_entity_is_the_record_state():
    assert searched(
        "Which NTEE code is assigned to Larkspur Fund's Ohio tax-exempt entity?"
    ) == {"provider": "propublica-nonprofits", "query": "Larkspur Fund", "state": "OH"}


def test_companies_house_is_the_register_asked_about_not_a_second_charity():
    assert searched(
        "What are the charity number and Companies House number of the Pennyroyal Trust in "
        "England and Wales, and when was it registered?"
    ) == {"provider": "uk-findthatcharity", "query": "Pennyroyal Trust", "limit": 10}


def test_a_place_after_a_name_ending_in_a_country_word_is_not_the_name():
    assert searched(
        "In the French business register, what are the SIREN and creation date of Drakemoor "
        "France in Bordeaux?"
    ) == {"provider": "fr-recherche-entreprises", "query": "Drakemoor France"}
