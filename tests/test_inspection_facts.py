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
        (
            "Which meat plants in Nebraska does USDA inspect",
            "food-plant-inspections:establishments.search",
        ),
        ("poultry plants inspected by USDA", "food-plant-inspections:establishments.search"),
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


def test_osha_enforcement_remains_alternate() -> None:
    assert "osha-enforcement:inspections.search" in matching_facts(
        "Has this plant had an OSHA violation"
    )[0].routes


@pytest.mark.parametrize(
    "question",
    ["papers about OSHA inspections", "FDA drug approvals this year", "FDA recalls of ice cream"],
)
def test_other_questions_stay_away(question: str) -> None:
    routes = [route for fact in matching_facts(question) for route in fact.routes]
    assert not {r for r in routes if r.startswith(("osha-enforcement", "fda-inspections"))}
