"""A bank the question describes by a word in its name, not by its full registered name."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.banks import BankQuery, collect
from pergamon.intents.finance import interpret
from pergamon.research import Record
from pergamon.run import Pick


def institution(cert: int, title: str, city: str, state: str, state_name: str) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:{cert}",
            kind="organization",
            title=title,
            url=f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert}",
            identifiers={"fdic_cert": str(cert)},
            facts={"headquarters": f"{city}, {state}", "jurisdiction": state_name},
        ),
    )


class FakeRun:
    def __init__(self, pages: list[list[Pick]]) -> None:
        self.pages = list(pages)
        self.notes: list[tuple[str, bool]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, call, size: int = 10, *, columns: tuple[str, ...] = ()):
        return self.pages.pop(0) if self.pages else []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


@pytest.mark.parametrize(
    "question",
    [
        "There is a private bank in Bedminster, New Jersey with Peapack in its name. "
        "What certificate number does it hold, and what is its full recorded name?",
        "A private bank in Bedminster, New Jersey carries the Peapack name. "
        "What certificate number does it hold, and what is its full recorded name?",
        "Which certificate number does the private bank in Bedminster, New Jersey called "
        "Peapack hold?",
        "What certificate number is held by a bank in Bedminster, New Jersey with Peapack "
        "in its registered name?",
    ],
)
def test_a_word_the_question_calls_part_of_the_name_is_the_subject(question: str):
    route = interpret(question)
    assert isinstance(route, BankQuery)
    assert route.subject == "Peapack"
    assert (route.head_city, route.head_state) == ("Bedminster", "NJ")
    assert route.calls[0].options["name"] == "Peapack"
    assert route.calls[0].options["state"] == "NJ"


def test_a_place_before_in_its_name_is_still_not_a_bank_name():
    route = interpret("Which bank in Bedminster, New Jersey holds certificate 11035?")
    assert not isinstance(route, BankQuery) or route.subject is None


async def test_the_partial_name_resolves_to_the_one_office_in_that_place():
    peapack = institution(
        11035, "Peapack Private Bank & Trust", "Bedminster", "NJ", "New Jersey"
    )
    route = interpret(
        "There is a private bank in Bedminster, New Jersey with Peapack in its name. "
        "What certificate number does it hold, and what is its full recorded name?"
    )
    assert isinstance(route, BankQuery)
    run = FakeRun(
        [
            [
                institution(900, "Peapack Community Bank", "Newark", "DE", "Delaware"),
                peapack,
            ],
            [peapack],
        ]
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["fdic-banks:11035"]
    assert rows[0].fields["certificate_number"].value == "11035"
    assert rows[0].fields["name"].value == "Peapack Private Bank & Trust"


async def test_a_national_charter_still_reports_no_chartering_state():
    camden = institution(4255, "The Camden National Bank", "Camden", "ME", "Maine")
    camden.record.facts["BKCLASS"] = "N"
    camden.record.facts["CHRTAGNT"] = "OCC"
    other = institution(2787, "Community Neighbor Bank", "Camden", "AL", "Alabama")
    route = interpret(
        "For The Camden National Bank, a New England depositor wants to know the "
        "chartering state and the certificate number."
    )
    assert isinstance(route, BankQuery) and route.wants_charter
    run = FakeRun([[camden, other], [camden]])
    rows = await collect(run, route)
    row = rows[0]
    assert row.fields["certificate_number"].value == "4255"
    assert row.fields["headquarters_state"].value == "Maine"
    assert row.fields["chartering_authority"].value == "OCC"
    assert "chartering_state" not in row.fields and "chartering_state" in row.gaps
