"""Which source answers a question about inspections, fines and the 340B program."""

from __future__ import annotations

import pytest

from pergamon.sales_facts import matching_facts, matching_gaps


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("Has this plant had an OSHA violation", "osha-violations:inspections.search"),
        ("Roofing contractors in Ohio fined by OSHA", "osha-violations:inspections.search"),
        ("OSHA citations for this warehouse company", "osha-violations:inspections.search"),
        ("Has the FDA inspected this food plant lately", "fda-inspections:sites.search"),
        ("drug manufacturers with an FDA form 483", "fda-inspections:sites.search"),
        ("Which snack makers were cited by the FDA for allergens", "fda-inspections:sites.search"),
        ("Is this hospital in the 340B program", "hrsa-340b:entities.search"),
        ("340B contract pharmacies of this clinic", "hrsa-340b:entities.search"),
    ],
)
def test_inspection_questions_reach_their_source(question: str, first: str) -> None:
    assert matching_facts(question)[0].routes[0] == first
    assert not matching_gaps(question)


@pytest.mark.parametrize(
    "question",
    [
        "Which meat plants in Nebraska does USDA inspect",
        "poultry plants inspected by USDA",
        "USDA establishment numbers of meat processors",
    ],
)
def test_usda_plants_are_not_fda_inspections(question: str) -> None:
    facts = matching_facts(question)
    assert facts[0].routes[0] == "food-plant-inspections:establishments.search"
    assert "no inspection results" in facts[0].limits
    assert "fda_inspections" not in [fact.id for fact in facts]


@pytest.mark.parametrize(
    ("question", "gap"),
    [
        ("Licensed asbestos contractors in Texas", "asbestos_licences_elsewhere"),
        (
            "How many rental licenses does this landlord hold in Baltimore",
            "rental_registrations_elsewhere",
        ),
    ],
)
def test_places_without_a_register_are_named_as_missing(question: str, gap: str) -> None:
    assert gap in [one.id for one in matching_gaps(question)]


@pytest.mark.parametrize(
    "question",
    ["papers about OSHA inspections", "FDA drug approvals this year", "FDA recalls of ice cream"],
)
def test_other_questions_stay_away(question: str) -> None:
    routes = [route for fact in matching_facts(question) for route in fact.routes]
    assert not {r for r in routes if r.startswith(("osha-violations", "fda-inspections"))}
