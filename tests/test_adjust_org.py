"""Wording that wraps a registrant's name must not change which registrant is searched.

Every name below is invented. The cases cover a possessive that closes a name before a
qualifier, an imperative that opens the sentence, a participle in sentence case, a
customer's deposits that are not a reported figure, and a name the question calls "part of
the name".
"""

from __future__ import annotations

from pergamon.intent import interpret as route_question
from pergamon.intents.finance import interpret as finance_route
from pergamon.intents.organizations import interpret as organization_route
from pergamon.registration import interpret as registration_route


def searched(route) -> dict:
    assert route is not None and route.calls, route
    return {"provider": route.calls[0].provider, **route.calls[0].options}


def test_a_possessive_name_closes_before_a_jurisdiction_qualifier():
    route = organization_route(
        "I'm checking the Quillfeather Foundation's U.S. tax-exempt standing. Which EIN is on "
        "its exemption record?"
    )
    assert searched(route)["query"] == "Quillfeather Foundation"


def test_an_imperative_does_not_join_the_name_that_follows():
    route = organization_route(
        "Take Marrowbrook Society Inc, the Denver clean-water group. Give the EIN on its U.S. "
        "exemption record."
    )
    assert searched(route)["query"] == "Marrowbrook Society Inc"


def test_a_hyphenated_name_that_starts_with_the_imperative_is_kept():
    route = organization_route("What is the EIN of Take-Two Foundation, a nonprofit in Ohio?")
    assert searched(route)["query"] == "Take-Two Foundation"


def test_a_participle_in_sentence_case_is_not_a_second_charity_name():
    route = registration_route(
        "Registered in England and Wales as a charity, the Harrowgate Trust for Orchard Heritage "
        "has what charity number, and on what date was its registration recorded?"
    )
    assert searched(route) == {
        "provider": "uk-findthatcharity",
        "query": "Harrowgate Trust for Orchard Heritage",
        "limit": 10,
    }


def test_the_full_router_sends_that_charity_question_to_the_register():
    route = route_question(
        "Registered in England and Wales as a charity, the Harrowgate Trust for Orchard Heritage "
        "has what charity number, and on what date was its registration recorded?"
    )
    assert searched(route)["provider"] == "uk-findthatcharity"


def test_a_sentence_initial_name_is_still_the_charity_name():
    route = registration_route(
        "Brindlewick Trust is a registered charity in England and Wales. What is its number?"
    )
    assert searched(route)["query"] == "Brindlewick Trust"


def test_deposits_a_bank_holds_for_a_customer_are_not_a_report_request():
    route = finance_route(
        "A Utah baker keeps money at Tamarack Bank. Tamarack Bank holds the deposits of a Utah "
        "baker. What is its certificate number and in which city is it headquartered?"
    )
    assert route.clarify is None
    assert searched(route)["name"] == "Tamarack Bank"


def test_a_reported_deposit_figure_still_needs_a_report_date():
    route = finance_route("What are the deposits of Tamarack Bank in its financial report?")
    assert route.clarify == "Which quarter-end report date (for example 2024-03-31)?"


def test_a_word_the_question_calls_part_of_the_name_is_the_search_name():
    route = finance_route(
        "Tamarack is part of the name of a community bank in Lehi, Utah. Give me its "
        "certificate number and its full recorded name."
    )
    assert searched(route)["name"] == "Tamarack"
    assert searched(route)["state"] == "UT"
