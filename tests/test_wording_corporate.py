"""Natural wording for registrant questions: possessives, topic openers and mixed asks."""

from __future__ import annotations

import pytest

from pergamon.intent import interpret
from pergamon.intents.organizations import OrganizationRoute
from pergamon.registration import DomesticRegister


def _organization(question: str) -> OrganizationRoute:
    route = interpret(question)
    assert isinstance(route, OrganizationRoute), question
    return route


@pytest.mark.parametrize(
    ("question", "provider", "name"),
    [
        (
            "For onboarding a counterparty, I need Veltrop AG's (the German machinery group) "
            "Legal Entity Identifier and the date its LEI record was first published.",
            "gleif",
            "Veltrop AG",
        ),
        (
            "Which LEI is on Harrowgate Holdings Ltd's record, and where is it registered?",
            "gleif",
            "Harrowgate Holdings Ltd",
        ),
        (
            "I'm verifying the Quillfeather Foundation's US tax-exempt status. Which EIN is "
            "on its exemption record?",
            "propublica-nonprofits",
            "Quillfeather Foundation",
        ),
        (
            "Regarding Tarnwick Archive Trust Inc, the Ohio history group: what EIN appears "
            "on its US exemption record?",
            "propublica-nonprofits",
            "Tarnwick Archive Trust Inc",
        ),
        (
            "Concerning Norvale Fiber Society Inc: which EIN does the IRS list for it?",
            "propublica-nonprofits",
            "Norvale Fiber Society Inc",
        ),
    ],
)
def test_possessives_and_topic_openers_are_not_part_of_the_name(
    question: str, provider: str, name: str
) -> None:
    route = _organization(question)
    assert route.calls[0].provider == provider
    assert route.calls[0].options["query"] == name


def test_a_city_asked_beside_a_registry_identifier_is_not_a_place_lookup() -> None:
    route = _organization(
        "Quillfeather Society, the Munich archive body, is in the global research "
        "organisation registry. Which ROR identifier is it, and which city is it recorded "
        "as being in?"
    )
    assert route.calls[0].provider == "ror"
    assert route.calls[0].options["query"] == "Quillfeather Society"


def test_a_plain_place_question_still_reaches_the_place_route() -> None:
    route = interpret("What city is the Eiffel Tower in, and what are its coordinates?")
    assert not isinstance(route, OrganizationRoute)


def test_a_register_jurisdiction_is_not_read_as_a_second_name() -> None:
    route = interpret(
        "Check the England and Wales charity register for the Fernhallow Relief Society: "
        "what charity number is it registered under, and when did registration begin?"
    )
    assert isinstance(route, DomesticRegister)
    assert route.name == "Fernhallow Relief Society"
    assert route.calls[0].provider == "uk-findthatcharity"


def test_a_charity_without_a_number_or_name_still_asks_for_one() -> None:
    route = interpret("Check the England and Wales charity register: what is the charity number?")
    assert route is not None and not route.calls
    assert route.clarify


def test_a_project_operator_question_keeps_its_operator_route() -> None:
    route = interpret("Which nonprofit runs Open Index and what is its EIN?")
    assert not isinstance(route, OrganizationRoute)
    assert type(route).__name__ == "OperatorRoute"


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Verifying Arden Assurances SA for a contract. What is its SIREN?", "Arden Assurances SA"),
        (
            "Pull up the University of Elmtree's entry in the research organisation registry. "
            "What is the ROR ID?",
            "University of Elmtree",
        ),
        (
            "Looking at the Wren Trust's entry on the England and Wales charity register, "
            "give the charity number.",
            "Wren Trust",
        ),
    ],
)
def test_registration_entry_preserves_the_name(question, expected):
    route = interpret(question)
    assert route and route.calls[0].options["query"] == expected


def test_requested_pay_of_an_individual_is_not_a_job_listing():
    route = interpret("What salary does a named sales manager currently earn at their employer?")
    assert route and route.unsupported and not route.calls
