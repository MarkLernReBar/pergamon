"""Plain health and language questions reach the source that holds the fact."""

from __future__ import annotations

import pytest

from pergamon.sales_facts import fact_routes, matching_gaps


@pytest.mark.parametrize(
    ("question", "route"),
    [
        ("Which EHR does this clinic use?", "health-record-systems:organizations.search"),
        ("Which hospitals in Ohio use MEDITECH?", "health-record-systems:hospitals.search"),
        ("medical groups in Texas that use athenahealth", "health-record-systems:groups.search"),
        ("clinics that switched to Epic last year", "health-record-systems:groups.search"),
        ("does the clinic name Epic in its job ads", "job-ad-tools:tools.mentioned"),
        ("Is this hospital in the 340B program?", "hrsa-340b:entities.search"),
        ("community health centers in Ohio by size", "hrsa-health-centers:organizations.search"),
        ("Which grants does this health center hold now?", "hrsa-health-centers:grants.search"),
        ("languages spoken in Harris County, Texas", "census-languages:areas.search"),
        ("ZIP codes where most people need an interpreter", "census-languages:areas.search"),
        ("California school districts by English learners", "us-schools:districts.search"),
        ("How many beds does this hospital have?", "cms-hospitals:hospitals.search"),
        ("What does Medicare pay this practice?", "cms-provider-metrics:practices.search"),
        (
            "Was this hospital fined over sign language interpreters?",
            "cms-hospitals:access_agreements.search",
        ),
        (
            "Which hospitals are these surgeons affiliated with?",
            "cms-hospital-affiliations:affiliations.search",
        ),
        (
            "cardiologists who see patients at a hospital in Dallas",
            "cms-hospital-affiliations:affiliations.search",
        ),
        (
            "Which hospitals does this doctor work at?",
            "cms-hospital-affiliations:affiliations.search",
        ),
    ],
)
def test_the_right_source_comes_first(question: str, route: str) -> None:
    assert fact_routes(question)[:1] == [route]
    assert not matching_gaps(question)


@pytest.mark.parametrize(
    "question",
    [
        "best programming languages by popularity",
        "speakers at this software conference",
        "papers about limited English patients",
        "interpreter services contracts open for bids",
    ],
)
def test_other_questions_are_left_alone(question: str) -> None:
    assert "census-languages:areas.search" not in fact_routes(question)
