from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from pergamon.banks import BankQuery, bank_geography, collect, matches_name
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
            identifiers={"fdic_cert": str(cert), "fdic_rssd_id": "123"},
            facts={"headquarters": f"{city}, {state}"},
        ),
    )


def financial(cert: int, metric: str, value: float) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:{cert}:2024-03-31:{metric}",
            kind="observation",
            title=f"FDIC {metric} CERT {cert} 2024-03-31",
            identifiers={"fdic_cert": str(cert)},
            facts={
                "metric": f"{metric}_thousand_usd",
                "value": value,
                "unit": "thousand_usd",
                "observed_at": "2024-03-31T04:00:00Z",
            },
        ),
    )


def office(cert: int, office_id: str, address: str) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:location:{cert}:{office_id}",
            kind="place",
            title="Bank office",
            identifiers={"fdic_cert": str(cert), "office_id": office_id},
            facts={"address": address, "place_type": "bank branch"},
        ),
    )


class FakeRun:
    def __init__(self, pages: list[list[Pick]]) -> None:
        self.pages = list(pages)
        self.notes: list[tuple[str, bool]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, call, size: int = 10, *, columns: tuple[str, ...] = ()):
        self.report.sources.append(SimpleNamespace(next_call=None))
        return self.pages.pop(0) if self.pages else []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def route(subject: str, **fields) -> BankQuery:
    return BankQuery(
        calls=[call("fdic-banks", "institutions.search", name=subject, limit=20)],
        subject=subject,
        **fields,
    )


def test_a_publisher_suffix_does_not_change_the_bank():
    assert matches_name("First-Citizens Bank & Trust Company", "First Citizens Bank")
    assert matches_name("Stock Yards Bank & Trust Company", "Stock Yards Bank")
    assert matches_name("Sutton Bank", "Sutton Bank")


def test_a_near_name_is_not_the_subject():
    assert not matches_name("First Citizens Community Bank", "First Citizens Bank")
    assert not matches_name("First State Bank Nebraska", "First State Bank")
    assert not matches_name("Horizon Bank", "First Citizens Bank")
    assert not matches_name("Bank of Sutton", "Sutton Bank")


def test_head_office_and_branch_geography_are_separate():
    assert bank_geography(
        "Sutton Bank is a community bank headquartered in Attica, Ohio.", "Sutton Bank"
    ) == ("Attica", "OH", None, None)
    assert bank_geography(
        "First Internet Bank of Indiana lists a branch in Tempe, Arizona.",
        "First Internet Bank of Indiana",
    ) == (None, None, "Tempe", "AZ")
    assert bank_geography(
        "The State Bank of Wynnewood in Oklahoma operates a single branch office.",
        "The State Bank of Wynnewood",
    ) == (None, "OK", None, None)


def test_trailing_clause_does_not_displace_the_named_state():
    assert bank_geography(
        "A bank in New Haven, Connecticut, that uses the Elm name. Which bank is it?",
        "Elm",
    ) == ("New Haven", "CT", None, None)


def test_state_inside_the_bank_name_is_not_geography():
    assert bank_geography(
        "What Federal Reserve RSSD identifier is registered for Simmons Bank, "
        "the Arkansas bank headquartered in Pine Bluff?",
        "Simmons Bank",
    ) == ("Pine Bluff", "AR", None, None)
    assert bank_geography(
        "A listing of Nebraska banks named 'First State Bank' turns up several separately "
        "chartered institutions. What is the certificate number of the one headquartered in "
        "Loomis, Nebraska?",
        "First State Bank",
    ) == ("Loomis", "NE", None, None)


def test_a_branch_state_is_not_inferred_as_the_head_office():
    assert bank_geography(
        "How many branches does First Citizens Bank have in Texas?", "First Citizens Bank"
    ) == (None, None, None, "TX")
    assert bank_geography(
        "Which branch office does First Internet Bank of Indiana list in Fishers, Indiana?",
        "First Internet Bank of Indiana",
    ) == (None, None, "Fishers", "IN")


def test_a_bare_state_after_headquartered_is_not_a_city():
    assert bank_geography("Which banks are headquartered in Texas?", None) == (
        None,
        "TX",
        None,
        None,
    )


async def test_financials_come_from_the_certificate_and_report_date():
    run = FakeRun(
        [
            [
                institution(11063, "First-Citizens Bank & Trust Company", "Raleigh", "NC"),
                institution(4433, "First Citizens Bank", "Mason City", "IA"),
                institution(4360, "Horizon Bank", "Michigan City", "IN"),
            ],
            [institution(11063, "First-Citizens Bank & Trust Company", "Raleigh", "NC")],
            [financial(11063, "total_assets", 217_724_000.0)],
        ]
    )
    rows = await collect(
        run,
        route(
            "First-Citizens Bank & Trust Company",
            wants="financials",
            report_date=date(2024, 3, 31),
            metric="total_assets",
        ),
    )
    assert len(rows) == 1
    assert rows[0].fields["total_assets_thousand_usd"].value == 217_724_000.0
    assert rows[0].fields["certificate_number"].value == "11063"
    assert not rows[0].gaps


async def test_an_ambiguous_name_is_not_collapsed_to_the_first_result():
    run = FakeRun(
        [
            [
                institution(13622, "Dayspring Bank", "Gothenburg", "NE"),
                institution(13868, "First State Bank Nebraska", "Lincoln", "NE"),
                institution(16333, "First State Bank", "Loomis", "NE"),
                institution(12244, "First State Bank", "Farnam", "NE"),
            ]
        ]
    )
    rows = await collect(run, route("First State Bank", head_city="Loomis", head_state="NE"))
    assert [row.fields["certificate_number"].value for row in rows] == ["16333"]


async def test_a_branch_place_selects_the_matching_office():
    run = FakeRun(
        [
            [institution(34607, "First Internet Bank of Indiana", "Fishers", "IN")],
            [institution(34607, "First Internet Bank of Indiana", "Fishers", "IN")],
            [
                office(34607, "592149", "51 W 3rd St, Tempe, AZ, 85281"),
                office(34607, "60772", "8701 E 116th St, Fishers, IN, 46038"),
            ],
        ]
    )
    rows = await collect(
        run,
        route(
            "First Internet Bank of Indiana",
            wants="branches",
            branch_city="Tempe",
            branch_state="AZ",
        ),
    )
    assert [row.fields["address"].value for row in rows] == ["51 W 3rd St, Tempe, AZ, 85281"]


async def test_a_branch_in_another_state_is_not_reported_as_the_answer():
    run = FakeRun(
        [
            [institution(4232, "The State Bank of Wynnewood", "Wynnewood", "OK")],
            [institution(4232, "The State Bank of Wynnewood", "Wynnewood", "OK")],
            [office(4232, "2776", "117 S Dean A Mcgee Ave, Wynnewood, OK, 73098")],
        ]
    )
    rows = await collect(
        run,
        route(
            "The State Bank of Wynnewood",
            wants="branches",
            branch_city="Tulsa",
            branch_state="OK",
        ),
    )
    assert len(rows) == 1 and rows[0].gaps
    assert any(incomplete for _, incomplete in run.notes)


async def test_the_identity_row_carries_the_head_office_and_certificate():
    run = FakeRun(
        [
            [institution(3890, "Simmons Bank", "Pine Bluff", "AR")],
            [institution(3890, "Simmons Bank", "Pine Bluff", "AR")],
        ]
    )
    rows = await collect(run, route("Simmons Bank", rssd=True))
    fields = rows[0].fields
    assert fields["certificate_number"].value == "3890"
    assert fields["headquarters"].value == "Pine Bluff, AR"
    assert fields["federal_reserve_rssd_id"].value == "123"
