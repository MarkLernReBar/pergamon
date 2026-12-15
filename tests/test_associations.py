"""Association helpers decide subject and geography fit for the money workflows."""

from __future__ import annotations

import pytest

from pergamon.associations import (
    canonical_tokens,
    distance_km,
    name_variants,
    same_organization_name,
    screening_aliases,
    state_code_for_name,
    state_from_dfirm,
    state_name,
)


def test_state_from_dfirm_reads_the_public_fips_prefix() -> None:
    assert state_from_dfirm("12086C") == "FL"  # Miami-Dade panel from the live NFHL
    assert state_from_dfirm("13121C") == "GA"
    assert state_from_dfirm("48113C") == "TX"
    assert state_from_dfirm("") is None
    assert state_from_dfirm("XX0000") is None


def test_state_code_accepts_codes_and_publisher_state_names() -> None:
    assert state_code_for_name("FL") == "FL"
    assert state_code_for_name("Florida") == "FL"
    assert state_code_for_name("GEORGIA") == "GA"
    assert state_code_for_name("west virginia") == "WV"
    assert state_code_for_name("U.S. Virgin Islands") == "VI"
    assert state_code_for_name("GULF OF MEXICO") is None
    assert state_code_for_name("") is None
    assert state_name("GA") == "Georgia" and state_name(None).startswith("an unrecognized")


def test_name_comparison_is_conservative_about_identity() -> None:
    # The same firm written differently.
    assert same_organization_name("SCHNEIDER NATIONAL CARRIERS INC", "Schneider National Carriers")
    assert same_organization_name(
        "DAIKIN COMFORT TECHNOLOGIES NA INC", "Daikin Comfort Technologies NA, Inc."
    )
    assert same_organization_name("A & C International Trade, Inc.", "A and C International Trade")
    # A name contained inside a longer different name is not a match.
    assert not same_organization_name("Schneider National", "Schneider National Carriers Inc")
    # Different firms sharing only a brand or a person's name stay different.
    assert not same_organization_name("Schneider National Carriers", "Schneider Electric")
    assert not same_organization_name("Daikin Applied Americas Inc", "Daikin Texas Technology LLC")
    assert not same_organization_name("Supachoke", "Schneider National Carriers Inc")
    assert not same_organization_name("Daikin", "Daikin Applied Americas Inc")
    assert not same_organization_name("", "Daikin")


def test_name_variants_treat_a_tdlr_parenthetical_as_the_firm() -> None:
    assert name_variants("CORNISH, RALPH EDWARD (CARRIER CORPORATION)") == ("CARRIER CORPORATION",)
    assert name_variants("Daikin Applied Americas Inc") == ("Daikin Applied Americas Inc",)


def test_screening_aliases_split_the_published_field() -> None:
    assert screening_aliases("Mohammed Mahmud ABU TAIR; Mohammad Mahmoud ABOU TAYR") == [
        "Mohammed Mahmud ABU TAIR",
        "Mohammad Mahmoud ABOU TAYR",
    ]
    assert screening_aliases("") == []


def test_distance_km_reports_kilometres_or_none_for_unusable_points() -> None:
    miami_to_carroll = distance_km(25.7617, -80.1918, "33.4757", "-85.238")
    assert miami_to_carroll is not None and miami_to_carroll > 500
    assert distance_km(25.7617, -80.1918, 25.7617, -80.1918) == 0.0
    assert distance_km(25.7617, -80.1918, "N/A", -85.238) is None
    assert distance_km(25.7617, -80.1918, ["33"], None) is None


def test_canonical_tokens_drop_only_legal_form_words() -> None:
    assert canonical_tokens("TESLA LOUISIANA INC") == ("tesla", "louisiana")
    assert canonical_tokens("CARRIERE HVAC") == ("carriere", "hvac")  # no stemming
    assert canonical_tokens("  ") == ()


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("CARRIERE HVAC", "Carrier HVAC"),
        ("CARRIERE, MICHAEL T (CARRIERE HVAC)", "CARRIERE HVAC"),
    ],
)
def test_person_rows_are_not_organization_matches(left: str, right: str) -> None:
    assert not same_organization_name(left, right)
