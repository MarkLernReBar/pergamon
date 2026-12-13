"""Regression tests for identity evidence found while scoring an independent panel.

Each recognized variation is paired with a different-entity case at the same
address or under the same name, so the tests show both that a true match is now
found and that evidence which separates two operators still wins.
"""

from __future__ import annotations

import pytest

from pergamon.resolution import EntityInput, Resolution, compare

ADDRESS = "500 Harbor Road, Duluth, MN 55802"
# Valid Norwegian organisation numbers (modulus 11); the third fails the check.
ORGNR_A = "812345672"
ORGNR_B = "712345675"
ORGNR_BAD = "812345673"


def pair(left: dict[str, object], right: dict[str, object]) -> Resolution:
    return compare(EntityInput.model_validate(left), EntityInput.model_validate(right))


def record(name: str, address: str = ADDRESS, **identifiers: str) -> dict[str, object]:
    return {"name": name, "address": address, "jurisdiction": "MN", "identifiers": identifiers}


# --- US DOT numbers --------------------------------------------------------


def test_different_usdot_numbers_separate_same_name_and_address() -> None:
    result = pair(
        record("Lakeshore Haulage, Inc.", usdot="1234567"),
        record("Lakeshore Haulage, Inc.", usdot="7654321"),
    )
    assert result.status == "different"
    assert "usdot" in result.reason


def test_same_usdot_number_matches_across_formats() -> None:
    result = pair(
        record("Lakeshore Haulage, Inc.", usdot="USDOT 01234567"),
        record("Lakeshore Haulage Incorporated", "9 Elm Street, Duluth, MN 55802", usdot="1234567"),
    )
    assert result.status == "match", result.reason
    assert "usdot" in result.reason


def test_usdot_on_one_side_is_not_evidence() -> None:
    result = pair(
        record("Lakeshore Haulage, Inc.", usdot="1234567"), record("Lakeshore Haulage, Inc.")
    )
    assert result.status == "match"
    assert "no common authoritative identifier" in result.reason
    elsewhere = pair(
        record("Lakeshore Haulage, Inc.", usdot="1234567"),
        record("Lakeshore Haulage, Inc.", "9 Elm Street, Duluth, MN 55802"),
    )
    assert elsewhere.status == "unresolved"


def test_usdot_agreement_does_not_override_different_legal_names() -> None:
    result = pair(
        record("Lakeshore Haulage, Inc.", usdot="1234567"),
        record("Northern Cartage, Inc.", usdot="1234567"),
    )
    assert result.status == "unresolved"


@pytest.mark.parametrize("value", ["123456789", "ABC123", "0"])
def test_malformed_usdot_values_are_not_identifiers(value: str) -> None:
    result = pair(
        record("Lakeshore Haulage, Inc.", usdot=value),
        record("Lakeshore Haulage, Inc.", usdot="1234567"),
    )
    assert result.status == "match"
    assert "no common authoritative identifier" in result.reason


# --- Norwegian organisation numbers ---------------------------------------


def test_matching_orgnr_resolves_as_versus_a_slash_s_and_dropped_diacritic() -> None:
    result = pair(
        record("Nordlys Marin AS", "Havnegata 3, 6004 Ålesund", orgnr="812 345 672"),
        record("Nordlys Marin A/S", "Havnegata 3, 6004 Alesund", orgnr=ORGNR_A),
    )
    assert result.status == "match", result.reason
    assert "orgnr" in result.reason


def test_matching_orgnr_survives_written_out_legal_form_and_different_offices() -> None:
    result = pair(
        record("Nordlys Marin AS", "Havnegata 3, 6004 Ålesund", orgnr=ORGNR_A),
        record("Nordlys Marin Aksjeselskap", "Kaigata 9, 5003 Bergen", orgnr=ORGNR_A),
    )
    assert result.status == "match", result.reason


def test_different_valid_orgnr_separate_same_name_and_address() -> None:
    result = pair(
        record("Nordlys Marin AS", orgnr=ORGNR_A),
        record("Nordlys Marin AS", orgnr=ORGNR_B),
    )
    assert result.status == "different"
    assert "orgnr" in result.reason


def test_orgnr_agreement_does_not_override_different_names_or_forms() -> None:
    assert (
        pair(
            record("Nordlys Marin AS", orgnr=ORGNR_A), record("Sjokrabbe Eksport AS", orgnr=ORGNR_A)
        ).status
        == "unresolved"
    )
    assert (
        pair(
            record("Nordlys Marin AS", orgnr=ORGNR_A), record("Nordlys Marin Ltd", orgnr=ORGNR_A)
        ).status
        == "unresolved"
    )


def test_orgnr_failing_checksum_is_not_positive_evidence() -> None:
    result = pair(
        record("Nordlys Marin AS", "Havnegata 3, 6004 Ålesund", orgnr=ORGNR_BAD),
        record("Nordlys Marin AS", "Kaigata 9, 5003 Bergen", orgnr=ORGNR_BAD),
    )
    assert result.status == "unresolved"
    assert "orgnr" not in result.reason


def test_conflicting_orgnr_with_failed_checksum_requires_review() -> None:
    left = record("Nordlys Marin AS", orgnr=ORGNR_A)
    right = record("Nordlys Marin AS", orgnr=ORGNR_BAD)
    left["jurisdiction"] = right["jurisdiction"] = "Norway"
    result = pair(left, right)
    assert result.status == "unresolved"
    assert "orgnr" in result.reason


# --- FDIC certificate key spelling ----------------------------------------


def test_fdic_cert_key_is_the_bank_certificate_authority() -> None:
    same = pair(
        record("Cedar Valley Trust Company", fdic_cert="21487"),
        record("Cedar Valley Trust Co.", "77 Lake Avenue, Duluth, MN 55803", fdic_cert="21487"),
    )
    assert same.status == "match", same.reason
    assert "cert" in same.reason
    different = pair(
        record("Cedar Valley Trust Company", fdic_cert="21487"),
        record("Valley Cedar Savings Bank", fdic_cert="30118"),
    )
    assert different.status == "different"


# --- Legal forms written out ----------------------------------------------


@pytest.mark.parametrize(
    ("abbreviated", "written"),
    [
        ("Alpina Werkzeug AG", "Alpina Werkzeug Aktiengesellschaft"),
        ("Alpina Werkzeug GmbH", "Alpina Werkzeug Gesellschaft mit beschränkter Haftung"),
        ("Alpina Werkzeug GmbH", "Alpina Werkzeug Gesellschaft mit beschraenkter Haftung"),
        ("Nordlys Marin AS", "Nordlys Marin Aksjeselskap"),
    ],
)
def test_written_out_legal_form_equals_its_abbreviation(abbreviated: str, written: str) -> None:
    assert pair(record(abbreviated), record(written)).status == "match"


def test_written_out_legal_form_does_not_equate_different_forms_or_names() -> None:
    forms = pair(
        record("Alpina Werkzeug AG"),
        record("Alpina Werkzeug Gesellschaft mit beschränkter Haftung"),
    )
    assert forms.status == "different"
    names = pair(record("Alpina Werkzeug AG"), record("Alpina Maschinen Aktiengesellschaft"))
    assert names.status == "different"


# --- Ordinal and numeric street variants ----------------------------------


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("700 3rd Street, Duluth, MN 55802", "700 Third St., Duluth, MN 55802"),
        ("525 8th Avenue SW, Duluth, MN 55802", "525 8 Avenue S.W., Duluth, MN 55802"),
        ("12 Fifth Avenue, Duluth, MN 55802", "12 5th Ave, Duluth, MN 55802"),
    ],
)
def test_ordinal_street_variants_corroborate_the_same_operator(left: str, right: str) -> None:
    assert (
        pair(record("Harbor Optical Ltd.", left), record("Harbor Optical Limited", right)).status
        == "match"
    )


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("700 3rd Street, Duluth, MN 55802", "700 4th Street, Duluth, MN 55802"),
        ("700 Third Street, Duluth, MN 55802", "700 Thirteenth Street, Duluth, MN 55802"),
        ("525 8th Avenue SW, Duluth, MN 55802", "525 18th Avenue SW, Duluth, MN 55802"),
        ("525 8th Avenue SW, Duluth, MN 55802", "525 8th Avenue NW, Duluth, MN 55802"),
        ("700 3rd Street, Duluth, MN 55802", "7003 Street, Duluth, MN 55802"),
    ],
)
def test_different_ordinal_streets_remain_different_establishments(left: str, right: str) -> None:
    result = pair(record("Harbor Optical Ltd.", left), record("Harbor Optical Ltd.", right))
    assert result.status == "unresolved"
    assert "addresses differ" in result.reason


def test_house_number_is_never_read_as_an_ordinal() -> None:
    result = pair(
        record("Harbor Optical Ltd.", "3rd Street, Duluth, MN 55802"),
        record("Harbor Optical Ltd.", "3 Street, Duluth, MN 55802"),
    )
    assert result.status != "match"
