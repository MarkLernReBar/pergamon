"""Bank identity and office geography the registry spells differently from the question."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pergamon.banks import (
    BankQuery,
    collect,
    core_name,
    matches_name,
    office_geography,
)
from pergamon.intents import call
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
            facts={
                "headquarters": f"{city}, {state}",
                "location": f"{city}, {state}",
                "jurisdiction": state,
                "website": "https://www.example.test",
            },
        ),
    )


class FakeRun:
    def __init__(self, pages: list[list[Pick]]) -> None:
        self.pages = list(pages)
        self.requested: list[dict[str, object]] = []
        self.notes: list[tuple[str, bool]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, record, limit, *, columns=(), **kwargs) -> list[Pick]:
        self.requested.append(dict(record.options))
        return self.pages.pop(0) if self.pages else []

    def note(self, text: str, *, incomplete: bool = False) -> None:
        self.notes.append((text, incomplete))


def test_a_status_descriptor_is_not_part_of_the_name():
    assert core_name("FDIC-insured Frost Bank") == "Frost Bank"
    assert core_name("federally insured Frost Bank") == "Frost Bank"
    assert core_name("The First National Bank") == "First National Bank"
    assert matches_name("Frost Bank", "FDIC-insured Frost Bank")
    assert not matches_name("Frost Bank of Texas Holdings Ltd", "FDIC-insured Frost Bank")


def test_an_ampersand_is_the_word_and():
    assert matches_name("Harbor Bank and Trust Company", "Harbor Bank & Trust")
    assert matches_name("Harbor Bank & Trust", "Harbor Bank and Trust")
    assert not matches_name("Harbor Bank Trust Company", "Harbor Bank & Trust Services")


def test_a_published_head_office_qualifier_counts_only_for_its_own_place():
    title = "Harbor Bank and Trust Company, of Ashford, Ohio"
    assert matches_name(title, "Harbor Bank & Trust", city="Ashford", state="OH")
    assert not matches_name(title, "Harbor Bank & Trust")
    assert not matches_name(title, "Harbor Bank & Trust", city="Dover", state="OH")
    assert not matches_name(title, "Harbor Bank & Trust", city="Ashford", state="KY")


def test_a_place_name_with_a_lowercase_connector_is_one_office_place():
    assert office_geography(
        "Which address does Peoples Bank list for its Isle of Palms, South Carolina office?",
        "Peoples Bank",
    )[2:4] == ("Isle of Palms", "SC")
    assert office_geography(
        "What does Lakeside Bank show for its Truth or Consequences, NM branch?", "Lakeside Bank"
    )[2:4] == ("Truth or Consequences", "NM")


def test_a_bank_name_before_the_word_branch_is_still_not_a_place():
    assert office_geography("Does Bank of Utica have a branch office?", "Bank of Utica")[2:4] == (
        None,
        None,
    )


def test_a_search_that_misses_the_other_spelling_is_repeated_with_it():
    bank = institution(4417, "Harbor Bank and Trust Company, of Ashford, Ohio", "Ashford", "OH")
    run = FakeRun([[], [bank], [bank]])
    query = BankQuery(
        calls=[call("fdic-banks", "institutions.search", name="Harbor Bank & Trust", active=True)],
        subject="Harbor Bank & Trust",
    )
    rows = asyncio.run(collect(run, query))
    assert [r.fields["certificate_number"].value for r in rows] == ["4417"]
    assert [r.get("name") for r in run.requested[:2]] == [
        "Harbor Bank & Trust",
        "Harbor Bank and Trust",
    ]


def test_the_other_spelling_is_not_searched_when_the_first_search_names_the_bank():
    bank = institution(5120, "Riverton Bank & Trust", "Riverton", "WY")
    run = FakeRun([[bank], [bank]])
    query = BankQuery(
        calls=[
            call("fdic-banks", "institutions.search", name="Riverton Bank & Trust", active=True)
        ],
        subject="Riverton Bank & Trust",
    )
    rows = asyncio.run(collect(run, query))
    assert rows and rows[0].fields["certificate_number"].value == "5120"
    assert [r.get("name") for r in run.requested].count("Riverton Bank and Trust") == 0


def test_a_name_without_a_conjunction_is_searched_once():
    run = FakeRun([[]])
    query = BankQuery(
        calls=[call("fdic-banks", "institutions.search", name="Quillan Bank", active=True)],
        subject="Quillan Bank",
    )
    assert asyncio.run(collect(run, query)) == []
    assert len(run.requested) == 1


def test_an_institution_cites_its_published_location_next_to_the_headquarters():
    bank = institution(7001, "Quillan Bank", "Dover", "DE")
    run = FakeRun([[bank], [bank]])
    query = BankQuery(
        calls=[call("fdic-banks", "institutions.search", name="Quillan Bank", active=True)],
        subject="FDIC-insured Quillan Bank",
    )
    [row] = asyncio.run(collect(run, query))
    assert row.fields["location"].path == "facts.location"
    assert row.fields["headquarters"].path == "facts.headquarters"
