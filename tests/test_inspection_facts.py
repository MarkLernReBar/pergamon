"""Which source answers a question about inspections, fines and the 340B program."""

from __future__ import annotations

import pytest

from pergamon.sales_facts import matching_facts, matching_gaps


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("Has this plant had an OSHA violation", "osha-enforcement:inspections.search"),
        ("Roofing contractors in Ohio fined by OSHA", "osha-enforcement:inspections.search"),
        ("OSHA citations for this warehouse company", "osha-enforcement:inspections.search"),
        ("When did the FDA last inspect this food plant", "fda-inspections:sites.search"),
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
    ["Which meat plants in Nebraska does USDA inspect", "poultry plants inspected by USDA"],
)
def test_usda_plants_are_still_named_as_missing(question: str) -> None:
    assert [one.id for one in matching_gaps(question)] == ["food_plant_inspections"]


@pytest.mark.parametrize(
    "question",
    ["papers about OSHA inspections", "FDA drug approvals this year", "FDA recalls of ice cream"],
)
def test_other_questions_stay_away(question: str) -> None:
    routes = [route for fact in matching_facts(question) for route in fact.routes]
    assert not {r for r in routes if r.startswith(("osha-enforcement", "fda-inspections"))}
