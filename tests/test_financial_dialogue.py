"""Context-rich money questions: placement, chartering, dated references and trade.

Each case uses a bank, place or period that is not in the recorded examples, so
the mechanism is exercised rather than a remembered answer.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from pergamon.banks import (
    BankQuery,
    bank_geography,
    branch_street,
    collect,
    label_name,
    matches_label,
    matches_name,
)
from pergamon.intents import call
from pergamon.intents.finance import interpret
from pergamon.research import Record
from pergamon.run import Pick


def institution(
    cert: int,
    title: str,
    city: str,
    state: str,
    *,
    state_name: str | None = None,
    bank_class: str | None = None,
) -> Pick:
    facts = {"headquarters": f"{city}, {state}"}
    if state_name:
        facts["jurisdiction"] = state_name
    if bank_class:
        facts["BKCLASS"] = bank_class
    return Pick(
        0,
        Record(
            id=f"fdic-banks:{cert}",
            kind="organization",
            title=title,
            url=f"https://banks.data.fdic.gov/bankfind-suite/bankfind/details/{cert}",
            identifiers={"fdic_cert": str(cert)},
            facts=facts,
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
    """A run that serves the pages a test declared, in order."""

    def __init__(self, pages: list[list[Pick]], totals: list[int | None] | None = None) -> None:
        self.pages = list(pages)
        self.totals = list(totals or [])
        self.notes: list[tuple[str, bool]] = []
        self.columns: list[tuple[str, ...]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, call, size: int = 10, *, columns: tuple[str, ...] = ()):
        self.columns.append(columns)
        total = self.totals.pop(0) if self.totals else None
        page = SimpleNamespace(total=total)
        self.report.sources.append(SimpleNamespace(next_call=None, page=page))
        return self.pages.pop(0) if self.pages else []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def route(subject: str | None, **fields) -> BankQuery:
    return BankQuery(
        calls=[call("fdic-banks", "institutions.search", name=subject or "", limit=20)],
        subject=subject,
        **fields,
    )


# ------------------------------------------------------------------ placement


def test_a_depositor_state_is_not_the_banks_head_office():
    question = (
        "A saver in Vermont keeps her money at Green Mountain Bank. "
        "Which certificate number does that institution hold?"
    )
    route_ = interpret(question)
    assert isinstance(route_, BankQuery)
    assert route_.subject == "Green Mountain Bank"
    geography = bank_geography(question, "Green Mountain Bank")
    assert geography[1] is None, geography
    assert route_.head_state is None


def test_a_location_inside_a_clause_about_the_bank_is_the_head_office():
    question = "A mutual bank in Rutland, Vermont carries the Otter Creek name."
    route_ = interpret(question)
    assert isinstance(route_, BankQuery)
    assert route_.head_city == "Rutland" and route_.head_state == "VT"
    assert route_.subject == "Otter Creek"


def test_a_reported_balance_sheet_item_is_not_a_personal_deposit():
    personal = interpret(
        "A customer in Idaho says her deposits are held by Teton Bank. "
        "Which certificate number does the institution hold?"
    )
    reported = interpret("How much did Teton Bank report in deposits for Q1 2024?")
    assert isinstance(personal, BankQuery) and personal.wants == "institution"
    assert isinstance(reported, BankQuery) and reported.wants == "financials"
    assert reported.report_date == date(2024, 3, 31)


def test_a_location_before_the_bank_is_introduced_is_not_its_head_office():
    assert bank_geography(
        "A small business owner in Billings, Montana banks with Beartooth Bank.",
        "Beartooth Bank",
    ) == (None, None, None, None)


# ------------------------------------------------------------------ name keys


def test_a_leading_article_is_not_part_of_the_registered_name():
    route_ = interpret("What certificate does The Granite State Bank hold?")
    assert isinstance(route_, BankQuery)
    assert route_.calls[0].options["name"] == "Granite State Bank"
    assert matches_name("Granite State Bank", "The Granite State Bank")


def test_a_hostname_label_is_only_a_registry_search_key():
    labels = {
        core
        for core in (
            label_name("seacoastbank"),
            label_name("mountaingrove"),
        )
    }
    assert labels == {"seacoast bank", "mountaingrove"}
    route_ = interpret(
        "While reading about a New Hampshire lender I found seacoastbank.com. "
        "What is its recorded name and Federal Deposit Insurance certificate number?"
    )
    assert isinstance(route_, BankQuery)
    assert route_.domain == "seacoastbank"
    assert route_.calls[0].options["name"] == "seacoast bank"
    assert {item.provider for item in route_.calls} == {"fdic-banks"}


def test_a_hostname_label_matches_the_title_without_its_spaces():
    assert matches_label("Cascade Bank", "cascadebank")
    assert matches_label("Cascade Bank, N.A.", "cascadebank")
    assert not matches_label("Cascade Community Bank", "cascadebank")
    assert not matches_label("Cascade Bank", "riverviewbank")


# --------------------------------------------------------------------- charter


def test_chartering_and_headquarters_are_different_questions():
    chartered = interpret(
        "A depositor asks which state charter the Quarry Hill Bank operates under."
    )
    headquartered = interpret("Which city is Quarry Hill Bank headquartered in?")
    assert isinstance(chartered, BankQuery) and chartered.wants_charter
    assert isinstance(headquartered, BankQuery) and not headquartered.wants_charter
    assert (
        bank_geography(
            "A bank chartered in the state of Washington keeps its head office in Spokane.",
            None,
        )[1]
        is None
    )


async def test_a_national_charter_is_not_reported_as_a_state_charter():
    run = FakeRun(
        [
            [
                institution(
                    2201,
                    "Quarry Hill Bank",
                    "Keene",
                    "NH",
                    state_name="New Hampshire",
                    bank_class="N",
                )
            ],
            [
                institution(
                    2201,
                    "Quarry Hill Bank",
                    "Keene",
                    "NH",
                    state_name="New Hampshire",
                    bank_class="N",
                )
            ],
        ]
    )
    rows = await collect(
        run,
        route("Quarry Hill Bank", wants_charter=True),
    )
    row = rows[0]
    assert "chartering_state" not in row.fields
    assert row.fields["charter_class_code"].value == "N"
    assert "chartering_state" in row.gaps
    assert run.columns[1] == ("BKCLASS", "CHRTAGNT")


async def test_a_state_charter_names_its_state_as_a_candidate():
    run = FakeRun(
        [
            [
                institution(
                    3302, "Pine Ridge Bank", "Cedar Falls", "IA", state_name="Iowa", bank_class="NM"
                )
            ],
            [
                institution(
                    3302, "Pine Ridge Bank", "Cedar Falls", "IA", state_name="Iowa", bank_class="NM"
                )
            ],
        ]
    )
    rows = await collect(run, route("Pine Ridge Bank", wants_charter=True))
    field = rows[0].fields["chartering_state"]
    assert field.value == "Iowa" and field.confidence == "candidate"


# -------------------------------------------------------- requested facts only


async def test_the_requested_head_office_selects_one_of_several_hits():
    run = FakeRun(
        [
            [
                institution(5102, "Cedar Valley Bank", "Waterloo", "IA"),
                institution(5103, "Cedar Valley Bank", "Spencer", "IA"),
                institution(5104, "Cedar Valley Bank", "Norfolk", "NE"),
            ],
            [institution(5103, "Cedar Valley Bank", "Spencer", "IA")],
        ]
    )
    rows = await collect(
        run,
        route("Cedar Valley Bank", head_city="Spencer", head_state="IA"),
    )
    assert len(rows) == 1
    assert rows[0].fields["certificate_number"].value == "5103"
    assert rows[0].fields["headquarters"].value == "Spencer, IA"
    assert {field.record_id for field in rows[0].fields.values()} == {"fdic-banks:5103"}


async def test_a_certificate_route_is_answered_from_the_publisher_record():
    run = FakeRun([[institution(6607, "Harbor Point Bank", "Rockland", "ME")]])
    rows = await collect(
        run,
        BankQuery(
            calls=[call("fdic-banks", "institutions.get", cert=6607)],
            wants="institution",
        ),
    )
    assert rows[0].fields["name"].value == "Harbor Point Bank"
    assert rows[0].fields["certificate_number"].value == "6607"
    assert rows[0].fields["headquarters"].value == "Rockland, ME"


async def test_a_partial_name_needs_the_head_office_to_become_the_subject():
    run = FakeRun(
        [
            [
                institution(7701, "Katahdin Trust Company", "Presque Isle", "ME"),
                institution(7702, "Katahdin-Bristol Bank", "Bristol", "ME"),
            ],
            [institution(7702, "Katahdin-Bristol Bank", "Bristol", "ME")],
        ]
    )
    rows = await collect(
        run,
        route("Katahdin", head_city="Bristol", head_state="ME"),
    )
    assert [row.fields["certificate_number"].value for row in rows] == ["7702"]


# ------------------------------------------------------------------ branches


def test_a_street_is_read_from_a_branch_question():
    street = branch_street(
        "Green Hill Bank lists a branch on Maple Avenue in Barre, Vermont. "
        "What address does that office report?"
    )
    assert street == "Maple Avenue"


async def test_a_branch_office_is_selected_by_street_city_and_state():
    run = FakeRun(
        [
            [institution(8801, "Green Hill Bank", "Montpelier", "VT")],
            [institution(8801, "Green Hill Bank", "Montpelier", "VT")],
            [
                office(8801, "9", "12 Elm St, Montpelier, VT, 05602"),
                office(8801, "10", "44 Maple Ave, Barre, VT, 05641"),
            ],
        ]
    )
    rows = await collect(
        run,
        route(
            "Green Hill Bank",
            wants="branches",
            branch_city="Barre",
            branch_state="VT",
            branch_street="Maple Avenue",
        ),
    )
    assert [row.fields["address"].value for row in rows] == ["44 Maple Ave, Barre, VT, 05641"]


async def test_a_branch_office_past_the_first_page_is_still_found():
    first_page = [
        office(9901, str(index), f"{index} Oak St, Rutland, VT, 05701") for index in range(1, 21)
    ]
    second_page = [office(9901, "21", "8 Depot Ave, Brandon, VT, 05733")]
    run = FakeRun(
        [
            [institution(9901, "Otter Creek Bank", "Rutland", "VT")],
            [institution(9901, "Otter Creek Bank", "Rutland", "VT")],
            first_page,
            second_page,
        ],
        totals=[None, None, 40, 40],
    )
    rows = await collect(
        run,
        route(
            "Otter Creek Bank",
            wants="branches",
            branch_city="Brandon",
            branch_state="VT",
            branch_street="Depot Avenue",
        ),
    )
    assert [row.fields["address"].value for row in rows] == ["8 Depot Ave, Brandon, VT, 05733"]


async def test_a_branch_with_no_matching_street_is_reported_as_a_gap():
    run = FakeRun(
        [
            [institution(8802, "Green Hill Bank", "Montpelier", "VT")],
            [institution(8802, "Green Hill Bank", "Montpelier", "VT")],
            [office(8802, "9", "12 Elm St, Montpelier, VT, 05602")],
        ]
    )
    rows = await collect(
        run,
        route(
            "Green Hill Bank",
            wants="branches",
            branch_city="Montpelier",
            branch_state="VT",
            branch_street="Cherry Lane",
        ),
    )
    assert rows[0].gaps and "address" not in rows[0].fields
    assert any(incomplete for _, incomplete in run.notes)


# ---------------------------------------------------------------- treasury debt


def test_a_treasury_series_label_names_the_united_states():
    for question in (
        "What total public debt outstanding figure was reported for 12 November 2010?",
        "What was the public debt outstanding on 30 April 2012?",
    ):
        route_ = interpret(question)
        assert route_ is not None and route_.calls, question
        assert route_.calls[0].capability == "debt_to_penny.series"
        assert route_.calls[0].options["start_date"] == route_.calls[0].options["end_date"]


def test_a_foreign_government_debt_still_asks_which_country():
    route_ = interpret("What was the government debt in 2020?")
    assert route_ is not None and route_.clarify


# ------------------------------------------------------------ treasury rates


def test_a_foreign_currency_names_the_reported_country():
    yen = interpret(
        "Using the Treasury reporting rate for 31 December 2021, how many yen equalled "
        "one US dollar?"
    )
    pound = interpret(
        "What Treasury reporting rate applied to the pound, in pounds per US dollar, "
        "at 31 March 2020?"
    )
    assert yen is not None and yen.calls[0].options["country"] == "Japan"
    assert pound is not None and pound.calls[0].options["country"] == "United Kingdom"
    assert yen.calls[0].options["start_date"] == "2021-12-31"
    assert pound.calls[0].options["start_date"] == "2020-03-31"


def test_a_rate_for_the_dollar_itself_is_still_unsupported():
    route_ = interpret("Treasury reporting rate of exchange for the United States in Q2 2023")
    assert route_ is not None and route_.unsupported


def test_a_monthly_rate_question_asks_for_the_month_it_reports():
    month = interpret("What average interest rate applied to Treasury bonds in August 2017?")
    year = interpret("What average interest rate applied to Treasury bonds in 2017?")
    assert month is not None and month.calls[0].options["start_date"] == "2017-08-31"
    assert month.calls[0].options["end_date"] == "2017-08-31"
    assert year is not None and year.calls[0].options["start_date"] == "2017-01-01"
    assert year.calls[0].options["end_date"] == "2017-12-31"


# ------------------------------------------------------------------ reference fx


def test_a_period_end_question_reads_one_published_day():
    close = interpret(
        "At the close of March 2012, how many Swiss francs could one euro buy at the "
        "daily reference rate?"
    )
    whole = interpret("EUR/CHF daily rates in March 2012")
    assert close is not None and close.calls[0].options["start_date"] == "2012-03-31"
    assert close.calls[0].options["end_date"] == "2012-03-31"
    assert whole is not None and whole.calls[0].options["start_date"] == "2012-03-01"


# -------------------------------------------------------------------- trade


def test_a_currency_adjective_is_not_a_trade_partner():
    canada = interpret(
        "What was the reported US dollar value of Canada's aluminium exports "
        "(HS heading 7601) to the United States in 2019?"
    )
    germany = interpret(
        "What was the total reported dollar value of Germany's machinery exports "
        "(HS heading 8471) to all destinations in 2020?"
    )
    assert canada is not None and germany is not None
    first, second = canada.calls[0].options, germany.calls[0].options
    assert (first["reporter_code"], first["partner_code"]) == (124, 842)
    assert first["flow"] == "X" and first["cmd_code"] == "7601"
    assert (second["reporter_code"], second["partner_code"]) == (276, 0)
    assert second["cmd_code"] == "8471"


# ------------------------------------------------------- unrelated or ambiguous


def test_unrelated_bank_questions_still_fall_through():
    for question in (
        "What is a bank reconciliation?",
        "How do I open a savings account?",
        "Where is the river bank in Lowell?",
        "What is the capital of Montana?",
        "How is a checking account different from a savings account?",
    ):
        assert interpret(question) is None, question


def test_an_ambiguous_bank_question_asks_for_the_missing_input():
    for question in (
        "What is the deposit insurance certificate number of the bank in Springfield?",
        "Which state charter does the bank operate under?",
        "What public debt figure was reported?",
        "What does a bank branch do with a deposit slip?",
    ):
        route_ = interpret(question)
        if route_ is None:
            continue
        assert route_.clarify or route_.unsupported, question


def test_an_unscored_greeting_is_not_a_finance_route():
    assert interpret("Hello, could you help me with something?") is None


def test_dated_reference_rows_carry_their_own_observation_date():
    route_ = interpret("What was the US national debt on 1 December 2015?")
    assert route_ is not None and route_.calls[0].options["start_date"] == "2015-12-01"
    assert date.fromisoformat(route_.calls[0].options["end_date"]) == date(2015, 12, 1)


async def test_registry_host_must_match_the_actual_published_site():
    bank = institution(7701, "Acme Bank", "Pine City", "MN")
    bank.record.facts["website"] = "https://www.acmebank.com/"
    query = route("Acme Bank", domain="acmebank", host="acmebank.com")
    rows = await collect(FakeRun([[bank], [bank]]), query)
    assert rows[0].fields["website"].value == "https://www.acmebank.com/"
    bank.record.facts["website"] = "https://www.acmebank.biz/"
    assert not await collect(FakeRun([[bank]]), query)


async def test_conflicting_bank_number_in_detail_cannot_override_search():
    a = institution(7701, "Acme Bank", "Pine City", "MN")
    b = institution(1234, "Acme Bank", "Pine City", "MN")
    assert not await collect(FakeRun([[a], [b]]), route("Acme Bank"))


async def test_even_single_bank_needs_matching_requested_head_office():
    bank = institution(7701, "Acme Bank", "Pine City", "MN")
    assert not await collect(FakeRun([[bank]]), route("Acme Bank", head_city="Omaha"))


async def test_a_prefix_alone_cannot_establish_a_bank():
    bank = institution(7701, "Acme Industries Bank", "Pine City", "MN")
    rows = await collect(FakeRun([[bank]]), route("Acme"))
    assert rows[0].fields["name"].confidence == "candidate"


async def test_confirmed_charter_points_to_the_issuer_not_the_fdic_office():
    bank = institution(
        9901, "Coast Bank", "Seattle", "WA", state_name="Washington", bank_class="NM"
    )
    bank.record.facts.update(website="https://www.coast.bank", CHRTAGNT="STATE")
    roster = Pick(
        2,
        Record(
            id="us-bank-charters:wa:coast-bank",
            kind="organization",
            title="Coast Bank",
            facts={
                "headquarters": "Seattle, WA",
                "jurisdiction": "Washington",
                "website": "https://coast.bank",
            },
        ),
    )
    rows = await collect(
        FakeRun([[bank], [bank], [roster]]), route("Coast Bank", wants_charter=True)
    )
    result = rows[0]
    assert result.links["charter"].status == "match" and not result.gaps
    assert result.fields["chartering_state"].source == 2
    assert result.fields["headquarters_state"].source == 0
    assert result.fields["chartering_state"].value == "Washington"
    roster.record.facts["website"] = "https://unrelated.bank"
    rows = await collect(
        FakeRun([[bank], [bank], [roster]]), route("Coast Bank", wants_charter=True)
    )
    assert not rows[0].links and "chartering_state" in rows[0].gaps
    assert rows[0].fields["chartering_state"].confidence == "candidate"
