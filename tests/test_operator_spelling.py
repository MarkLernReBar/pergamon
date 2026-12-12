"""Regression tests for real orthographic variation in legal operator names.

Each supported variation is paired with a rejection case at the same complete
street address, so the tests prove both that the variation is recognized and
that the evidence which distinguishes a different operator still wins.
"""

from __future__ import annotations

import pytest

from pergamon.resolution import EntityInput, Resolution, compare

ADDRESS = "123 Main Street, Springfield, IL 62704"


def compare_pair(left: dict[str, object], right: dict[str, object]) -> Resolution:
    return compare(
        EntityInput.model_validate(left),
        EntityInput.model_validate(right),
    )


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        # German umlaut written with its official digraph.
        ("Müller GmbH", "Mueller GmbH"),
        ("Straße Bau AG", "Strasse Bau AG"),
        # German conjunction inside an incorporated limited partnership.
        ("Müller GmbH & Co. KG", "Mueller GmbH und Co. KG"),
        ("Muller GmbH & Co. KG", "Muller GmbH und Co KG"),
        # Dutch conjunction with Dutch legal forms.
        ("Jansen & Zonen B.V.", "Jansen en Zonen BV"),
        ("Jansen BV & Co", "Jansen BV en Co"),
        # Saint abbreviated in a name.
        ("St. Mary Hospital Inc", "Saint Mary Hospital Inc"),
        ("St Mary Hospital Inc", "Saint Mary Hospital Inc"),
        # Leading definite article.
        ("The Acme Widgets Company", "Acme Widgets Co"),
        ("Le Chateau Inc", "Chateau Inc"),
        ("De Vries Holding B.V.", "Vries Holding BV"),
        # Written ordinal against its digit form.
        ("First Street Auto LLC", "1st Street Auto LLC"),
        ("Second Avenue Deli LLC", "2nd Avenue Deli LLC"),
        ("Fifth Third Bank", "5th Third Bank"),
        # Apostrophe or detached single-letter boundary.
        ("O'Reilly Auto Parts Inc", "O Reilly Auto Parts Inc"),
        ("OReilly Auto Parts Inc", "O'Reilly Auto Parts Inc"),
        ("St. John's Ltd", "Saint Johns Ltd"),
    ],
)
def test_orthographic_variants_match_with_a_full_address(
    left_name: str, right_name: str
):
    result = compare_pair(
        {"name": left_name, "address": ADDRESS},
        {"name": right_name, "address": ADDRESS},
    )
    assert result.status == "match", result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name", "expected"),
    [
        # An umlaut and its digraph agree; a bare letter is a third spelling.
        ("Mueller GmbH", "Muller GmbH", "different"),
        ("Grun GmbH", "Gruen GmbH", "different"),
        # The connective identifies the form; it does not erase it.
        ("Muller GmbH", "Muller GmbH und Co KG", "different"),
        # A shared connective does not merge different name parts.
        ("Jansen & Zonen BV", "Jansen & Broers BV", "different"),
        ("Jansen en Zonen BV", "Jansen BV", "different"),
        # Saint is normalized only where the abbreviation is the same token.
        ("St Mary Hospital Inc", "Saint Marys Hospital Inc", "different"),
        ("St Marys Hospital Inc", "Saint Marie Hospital Inc", "different"),
        # "St" before a legal form still means Street inside a name.
        ("Main St LLC", "Main Saint LLC", "different"),
        # A fixed article compound keeps the family name intact.
        ("De La Cruz Trucking LLC", "La Cruz Trucking LLC", "different"),
        # German homographs of English words are not treated as articles.
        ("Die Cutting Services LLC", "Cutting Services LLC", "different"),
        # Different ordinals stay different operators.
        ("First Street Auto LLC", "Second Street Auto LLC", "different"),
        ("First Street Auto LLC", "Third Street Auto LLC", "different"),
        # A detached letter is a boundary variant, not a rename.
        ("O Reilly Auto Parts Inc", "Reilly Auto Parts Inc", "different"),
        ("O'Reilly Auto Parts Inc", "Reilly Auto Parts Inc", "different"),
        # Legal forms are never inferred from a spelling variant.
        ("Acme Widgets LLC", "Acme Widgets Inc", "different"),
        ("Acme Widgets LLC", "Acme Widgets Limited", "different"),
    ],
)
def test_spelling_variants_do_not_overlook_a_real_difference(
    left_name: str, right_name: str, expected: str
):
    result = compare_pair(
        {"name": left_name, "address": ADDRESS},
        {"name": right_name, "address": ADDRESS},
    )
    assert result.status == expected, result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        ("Müller GmbH", "Mueller GmbH"),
        ("Müller GmbH & Co. KG", "Mueller GmbH und Co. KG"),
        ("Jansen & Zonen B.V.", "Jansen en Zonen BV"),
        ("St. Mary Hospital Inc", "Saint Mary Hospital Inc"),
        ("Le Chateau Inc", "Chateau Inc"),
        ("First Street Auto LLC", "1st Street Auto LLC"),
        ("O'Reilly Auto Parts Inc", "O Reilly Auto Parts Inc"),
    ],
)
def test_variant_alone_does_not_match_without_corroborating_address(
    left_name: str, right_name: str
):
    result = compare_pair({"name": left_name}, {"name": right_name})
    assert result.status == "unresolved", result.reason


@pytest.mark.parametrize(
    ("left_name", "right_name"),
    [
        ("Müller GmbH", "Mueller GmbH"),
        ("Müller GmbH & Co. KG", "Mueller GmbH und Co. KG"),
        ("St Mary Hospital Inc", "Saint Mary Hospital Inc"),
    ],
)
def test_variant_with_an_agreeing_identifier_matches(
    left_name: str, right_name: str
):
    result = compare_pair(
        {
            "name": left_name,
            "address": ADDRESS,
            "identifiers": {"ein": "12-3456789"},
        },
        {
            "name": right_name,
            "address": ADDRESS,
            "identifiers": {"ein": "123456789"},
        },
    )
    assert result.status == "match", result.reason


def test_variant_does_not_weaken_the_identifier_legal_form_guard():
    result = compare_pair(
        {"name": "Acme LLC", "address": ADDRESS, "identifiers": {"ein": "12-3456789"}},
        {"name": "Acme Inc", "address": ADDRESS, "identifiers": {"ein": "123456789"}},
    )
    assert result.status == "unresolved", result.reason


def test_variant_does_not_override_conflicting_jurisdiction():
    result = compare_pair(
        {"name": "Müller GmbH", "address": ADDRESS, "jurisdiction": "Illinois"},
        {"name": "Mueller GmbH", "address": ADDRESS, "jurisdiction": "Germany"},
    )
    assert result.status == "unresolved", result.reason


def test_variant_does_not_override_differing_street_address():
    result = compare_pair(
        {"name": "Müller GmbH", "address": "123 Main Street, Springfield, IL 62704"},
        {"name": "Mueller GmbH", "address": "456 Main Street, Springfield, IL 62704"},
    )
    assert result.status == "unresolved", result.reason
