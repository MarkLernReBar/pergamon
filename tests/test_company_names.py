"""Company names, however they are written."""

from __future__ import annotations

import pytest

from pergamon.company_names import (
    WantedName,
    bare_name,
    fitting,
    name_words,
    spelled,
    spellings,
    word_choices,
)


@pytest.mark.parametrize(
    ("asked", "found", "match"),
    [
        ("B. & F. SAMPLE CO", "B & F Sample", "same_but_ending_or_short_form"),
        ("B & F Sample", "B AND F SAMPLE COMPANY", "same_but_ending_or_short_form"),
        ("B & F Sample", "B&F SAMPLE", "same"),
        ("J. B. Sample", "JB SAMPLE", "same"),
        ("Sample Bros", "Sample Brothers, Inc.", "same_but_ending_or_short_form"),
        ("Sample Construction", "SAMPLE CONSTR CO", "same_but_ending_or_short_form"),
        ("Sample Mfg. Co.", "Sample Manufacturing Company", "same_but_ending_or_short_form"),
        ("SAMPLE INC", "SAMPLE, INC", "same"),
        ("Sample Company of Texas", "SAMPLE CO OF TEXAS", "same_but_ending_or_short_form"),
        ("Sample", "Sample Roofing", "starts_with"),
        ("Sample Roofing", "The New Roofing by Sample", "holds_the_words"),
        ("O'Sample Pools", "OSAMPLE POOLS LLC", "same_but_ending_or_short_form"),
        ("Sample Brothers", "Sample Moving", None),
        ("Sample Construction", "Sample Consulting", None),
    ],
)
def test_how_near_two_names_are(asked: str, found: str, match: str | None) -> None:
    assert WantedName(asked).match(found) == match


def test_short_forms_do_not_touch_the_name_of_a_person() -> None:
    assert WantedName("Pat Bros", person=True).match("Pat Brothers") is None


def test_a_search_asks_for_every_way_to_write_a_word() -> None:
    assert spelled("CONSTRUCTION") == ["CONST"]
    assert set(spelled("BROS")) == {"BROS", "BROTHERS"}
    sql = WantedName("O'Sample Bros").sql("name", "trade")
    assert "like '%BROTHERS%'" in sql and "like '%OSAMPLE%'" in sql
    assert "upper(trade)" in sql


def test_spellings_for_a_source_that_matches_letters() -> None:
    assert {"B & F SAMPLE CO", "B AND F SAMPLE CO", "B&F SAMPLE COMPANY"} <= {
        *spellings("B. & F. SAMPLE CO")
    }
    assert {"J.B. SAMPLE", "J. B. SAMPLE", "J B SAMPLE"} <= {*spellings("JB Sample")}
    assert spellings("Sample Bros")[0] == "Sample Bros"
    assert "SAMPLE BROTHERS" in spellings("Sample Bros")
    # A short first word is not a set of initials.
    assert spellings("St Sample") == ["St Sample"]
    assert len(spellings("A & B Bros Construction Services Co")) == 10


def test_a_bare_name_loses_only_its_ending() -> None:
    assert bare_name("The B. & F. Sample Co., Inc.") == "B. & F. SAMPLE"
    assert bare_name("Company") == "COMPANY"
    assert name_words("S\u00e4mple & Co. L.L.C.") == ["SAMPLE", "CO", "LLC"]


@pytest.mark.parametrize("name", ["B. & F. MACHINE CO", "B & F Machine", "B and F Machine, Inc."])
def test_a_publisher_that_finds_parts_is_asked_for_every_way_to_write_initials(name: str) -> None:
    initials, machine = word_choices(name)
    assert set(initials) == {"B & F", "B&F", "B AND F", "B. & F"}
    assert machine[0] == "MACHINE"


def test_word_choices_hold_short_forms_and_drop_the_legal_ending() -> None:
    assert word_choices("Smith Bros. Trucking LLC") == [
        ["SMITH"],
        ["BROS", "BROTHERS"],
        ["TRUCKING"],
    ]
    assert word_choices("T.D. Example") == [["TD", "T D", "T.D"], ["EXAMPLE"]]
    assert word_choices("O'Brien 50%") == [["O'BRIEN"], ["50%"]]
    assert word_choices("plumbing") == [["PLUMBING"]]
    assert word_choices("&") == [["&"]]
    assert word_choices("") == []


def test_rows_that_hold_the_words_come_before_letters_inside_a_word() -> None:
    names = ["Elm Bros Inc", "HELMS TOOLS", "The Elm Company", "St. Elm Supply", "Fir Co"]

    def ask(text: str) -> list[tuple[int, str]]:
        return fitting(text, names, lambda name: (name, None))

    assert ask("Elm") == [(2, "Elm Bros Inc"), (1, "The Elm Company"), (3, "St. Elm Supply")]
    assert ask("Elm Brothers") == [(1, "Elm Bros Inc")]
    assert ask("Saint Elm") == [(2, "St. Elm Supply")]
    assert ask("ools") == [(4, "HELMS TOOLS")]
    assert ask("Oak") == ask("&") == []
