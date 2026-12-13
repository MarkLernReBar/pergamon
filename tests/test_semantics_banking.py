"""Bank subjects named by certificate, website or question wording, with place evidence.

A trailing city or state belongs to the question, not to the registered name, unless it
is part of a legal "of <State>" name.  A branch can be named by a place that leads the
office word, and a web address is not a street address.
"""

from __future__ import annotations

from types import SimpleNamespace

from pergamon.banks import BankQuery, bank_geography, collect, split_place_suffix
from pergamon.intents.finance import interpret
from pergamon.research import Record
from pergamon.run import Pick


def institution(cert: int, title: str, city: str, state: str) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:{cert}",
            kind="organization",
            title=title,
            url=f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert}",
            identifiers={"fdic_cert": str(cert)},
            facts={"headquarters": f"{city}, {state}", "jurisdiction": state},
        ),
    )


class FakeRun:
    def __init__(self, pages: list[list[Pick]]) -> None:
        self.pages = list(pages)
        self.notes: list[tuple[str, bool]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, record, limit, *, columns=(), **kwargs) -> list[Pick]:
        return self.pages.pop(0) if self.pages else []

    def note(self, text: str, *, incomplete: bool = False) -> None:
        self.notes.append((text, incomplete))


def query(question: str) -> BankQuery:
    found = interpret(question)
    assert isinstance(found, BankQuery) and found.calls
    return found


def test_a_place_before_the_branch_word_names_the_branch():
    found = query("Where is the Dalton, Georgia branch of Peoples Savings Bank located?")
    assert found.wants == "branches"
    assert (found.branch_city, found.branch_state) == ("Dalton", "GA")
    assert found.calls[0].options["name"] == "Peoples Savings Bank"
    assert "state" not in found.calls[0].options


def test_the_bank_name_is_not_taken_for_the_branch_place():
    found = query("What is the address of the Harbor Savings Bank branch in Astoria, Oregon?")
    assert (found.branch_city, found.branch_state) == ("Astoria", "OR")
    assert bank_geography("Where is the Peoples Savings Bank branch?", "Peoples Savings Bank")[
        2:
    ] == (None, None)


def test_a_trailing_city_with_a_state_is_separated_from_the_name():
    question = "What were the total assets of Farmers Bank of Willow Hill, Illinois at 2021-12-31?"
    assert split_place_suffix(question, "Farmers Bank of Willow Hill") == (
        "Farmers Bank",
        "Willow Hill",
        "IL",
    )
    found = query(
        "How much net income did Merchants Bank of Salem, Indiana report to the FDIC "
        "for the year ended December 31, 2022?"
    )
    assert found.wants == "financials" and found.name_place == "Salem"
    assert found.calls[0].options["name"] == "Merchants Bank"
    assert (found.head_city, found.head_state) == ("Salem", "IN")


def test_legal_of_state_names_keep_their_ending():
    for question, name in (
        ("Is Citizens Bank of Kentucky, Kentucky active?", "Citizens Bank of Kentucky"),
        ("Where is Bank of Utica, New York headquartered?", "Bank of Utica"),
        ("What is the certificate number of Stockman Bank of Montana?", "Stockman Bank of Montana"),
    ):
        assert split_place_suffix(question, name) == (name, None, None)


async def test_a_registered_name_that_ends_with_its_city_still_matches():
    found = query("What is the headquarters city of First National Bank of Omaha, Nebraska?")
    assert found.calls[0].options["name"] == "First National Bank" and found.name_place == "Omaha"
    run = FakeRun(
        [
            [
                institution(1, "First National Bank of Omaha", "Omaha", "NE"),
                institution(2, "First National Bank", "Lincoln", "NE"),
            ],
            [institution(1, "First National Bank of Omaha", "Omaha", "NE")],
        ]
    )
    rows = await collect(run, found)
    assert [row.key for row in rows] == ["fdic-banks:1"]


async def test_a_short_name_is_matched_once_its_city_is_the_head_office():
    found = query("What were the total assets of Merchants Bank of Salem, Indiana on 2022-12-31?")
    run = FakeRun(
        [
            [
                institution(7, "Merchants Bank", "Salem", "IN"),
                institution(8, "Merchants Bank", "Winona", "MN"),
            ],
            [institution(7, "Merchants Bank", "Salem", "IN")],
        ]
    )
    await collect(run, found)
    assert not [text for text, incomplete in run.notes if "More than one" in text]


def test_a_name_after_an_identifier_word_is_still_found():
    found = query(
        "What are the FDIC certificate number and the Federal Reserve RSSD ID of Bar Harbor Bank?"
    )
    assert found.calls[0].options["name"] == "Bar Harbor Bank" and found.rssd


def test_a_trust_company_with_an_appositive_is_a_bank_name():
    found = query(
        "What is the web address and home city of Glens Falls Trust Company, the New York bank?"
    )
    assert found.wants == "institution" and found.head_state == "NY"
    assert found.calls[0].options["name"] == "Glens Falls Trust Company"


def test_a_web_address_is_not_a_street_address():
    assert query("What is the web address of Lake Shore Bank?").wants == "institution"
    assert query("What is the address of the Lake Shore Bank branch in Erie?").wants == "branches"
