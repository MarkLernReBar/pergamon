"""The state a question attaches to a bank, however it writes that state.

A state can arrive as the owner of the name ("Oklahoma's State Bank") or as the frame
of an earlier clause ("Nebraska has several banks named ..."), while the head office is
named in a later clause.  Either way the search must carry the state and the plain name,
so the requested office is on the first page.
"""

from __future__ import annotations

from types import SimpleNamespace

from pergamon.banks import BankQuery, bank_geography, collect, possessive_state
from pergamon.intents import call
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


def route(**fields) -> BankQuery:
    return BankQuery(
        calls=[call("fdic-banks", "institutions.search", name="x", active=True)], **fields
    )


def test_a_possessive_state_leaves_the_registered_name():
    assert possessive_state("Oklahoma's State Bank of Wynnewood") == (
        "OK",
        "State Bank of Wynnewood",
    )
    assert possessive_state("New York's Adirondack Trust Company") == (
        "NY",
        "Adirondack Trust Company",
    )
    assert possessive_state("Ohio's Farmers and Merchants Bank") == (
        "OH",
        "Farmers and Merchants Bank",
    )


def test_a_possessive_owner_that_is_not_a_state_is_left_alone():
    assert possessive_state("People's United Bank") == (None, "People's United Bank")
    assert possessive_state("First State Bank") == (None, "First State Bank")


def test_a_possessive_state_is_the_head_office_state():
    assert bank_geography(
        "Oklahoma's State Bank of Wynnewood has just one branch office.",
        "Oklahoma's State Bank of Wynnewood",
    ) == (None, "OK", None, None)


def test_an_earlier_clause_supplies_the_state_for_a_later_head_office():
    assert bank_geography(
        "Kansas has several separately chartered banks all named Prairie State Bank. "
        "Which certificate number belongs to the one headquartered in Satanta?",
        "Prairie State Bank",
    ) == ("Satanta", "KS", None, None)
    assert bank_geography(
        "Nebraska has several separately chartered banks all named First State Bank. "
        "What is the certificate number of the one headquartered in Loomis?",
        "First State Bank",
    ) == ("Loomis", "NE", None, None)


def test_two_states_are_not_collapsed_into_a_head_office_state():
    # The state in the first clause is not attached to the searched bank, which a
    # branch clause places in another state.  Neither becomes the head office.
    assert bank_geography(
        "Texas has the most banks. What is the address of the branch of "
        "First State Bank in Nebraska?",
        "First State Bank",
    ) == (None, None, None, "NE")


def test_the_interpreter_searches_the_plain_name_in_the_possessive_state():
    found = interpret(
        "Oklahoma's State Bank of Wynnewood has just one branch office — "
        "what street address is on file for it?"
    )
    assert isinstance(found, BankQuery) and found.calls
    options = found.calls[0].options
    assert options["name"] == "State Bank of Wynnewood"
    assert options["state"] == "OK"
    assert found.head_state == "OK"


def test_the_interpreter_searches_the_state_named_in_an_earlier_clause():
    found = interpret(
        "Kansas has several separately chartered banks all named Prairie State Bank. "
        "What is the certificate number of the one headquartered in Satanta?"
    )
    assert isinstance(found, BankQuery) and found.calls
    options = found.calls[0].options
    assert options["name"] == "Prairie State Bank"
    assert options["state"] == "KS"
    assert found.head_city == "Satanta" and found.head_state == "KS"


async def test_a_state_qualified_name_selects_the_named_head_office():
    run = FakeRun(
        [
            [
                institution(1, "State Bank of Wynnewood", "Wynnewood", "OK"),
                institution(2, "State Bank of Wynnewood", "Wynnewood", "OK"),
                institution(3, "State Bank of Wynnewood", "Wynnewood", "AR"),
            ],
            [institution(1, "State Bank of Wynnewood", "Wynnewood", "OK")],
        ]
    )
    rows = await collect(run, route(subject="State Bank of Wynnewood", head_state="OK"))
    # The out-of-state namesake is excluded; the two matching charters stay candidates
    # rather than being collapsed to the first row.
    assert [row.fields["certificate_number"].value for row in rows] == ["1", "2"]
    assert {row.fields["certificate_number"].confidence for row in rows} == {"candidate"}
    assert run.notes == [("More than one institution matches this name and location.", True)]


async def test_a_head_office_city_outside_the_qualified_state_is_not_cited():
    run = FakeRun(
        [
            [
                institution(41, "Prairie State Bank", "Satanta", "KS"),
                institution(42, "Prairie State Bank", "Satanta", "CO"),
            ]
        ]
    )
    rows = await collect(
        run, route(subject="Prairie State Bank", head_city="Satanta", head_state="CO")
    )
    assert [row.fields["certificate_number"].value for row in rows] == ["42"]
    assert not rows[0].gaps
