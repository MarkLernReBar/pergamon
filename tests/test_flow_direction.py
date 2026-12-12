"""Which way round a money or trade figure is read.

Both live reports reversed the direction of the figure they returned: a rate
asked "how many euros did a US dollar buy" came back as EUR/USD (one euro priced
in dollars) instead of USD/EUR, and a "US-dollar value of Canada's exports to the
United States" came back with the United States as the reporter because the
currency name carried a country.  Direction has to come from the sentence (who
converts into what, who reports the trade, which flow it is), never from the unit
a figure happens to be denominated in or from which currency looks larger.
"""

from __future__ import annotations

import pytest

from pergamon.intents.finance import interpret


def one(route, capability: str) -> dict:
    assert route is not None and route.calls, route
    matches = [call for call in route.calls if call.capability == capability]
    assert len(matches) == 1, [call.capability for call in route.calls]
    return matches[0].options


def pair(route) -> tuple[str, list[str]]:
    options = one(route, "rates.range")
    return options["base"], options["symbols"]


def trade(route) -> tuple[int, int, str]:
    options = one(route, "trade.preview")
    return options["reporter_code"], options["partner_code"], options["flow"]


# ----------------------------------------------------------- reference rates


@pytest.mark.parametrize(
    "question,base,quote",
    [
        (
            "According to the daily published reference rate, how many euros did a US "
            "dollar buy on 4 January 1999?",
            "USD",
            "EUR",
        ),
        (
            "At the reference rate on 4 January 1999, how many US dollars did a euro buy?",
            "EUR",
            "USD",
        ),
        (
            "On 3 March 2020, how many Canadian dollars did a Japanese yen buy?",
            "JPY",
            "CAD",
        ),
        (
            "On 3 March 2020, how many Japanese yen did a Canadian dollar buy?",
            "CAD",
            "JPY",
        ),
        ("In January 2024, how many euros could a pound buy?", "GBP", "EUR"),
        ("In January 2024, how many pounds could a euro buy?", "EUR", "GBP"),
        ("How many dollars per euro on 2 January 2024?", "EUR", "USD"),
        ("How many euros per dollar on 2 January 2024?", "USD", "EUR"),
        # The smaller unit is not the base just because it is smaller.
        ("On 2 January 2024, how many yen did a euro buy?", "EUR", "JPY"),
        # A stated amount still attaches to the currency it is stated in.
        ("How much is 100 euros in dollars on 2 January 2024?", "EUR", "USD"),
        # No conversion question: the first named currency is the one priced.
        ("What did a US dollar buy in euros on 4 January 1999?", "USD", "EUR"),
        (
            "What was the euro to dollar exchange rate on March 3, 2024?",
            "EUR",
            "USD",
        ),
    ],
)
def test_a_rate_keeps_the_currency_being_priced_as_the_base(question, base, quote):
    options = one(interpret(question), "rates.range")
    assert (options["base"], options["symbols"]) == (base, [quote])


def test_an_unordered_pair_asks_which_direction_instead_of_choosing_one():
    route = interpret("What was the exchange rate between the euro and the US dollar in 2024?")
    assert route is not None and route.clarify, route
    assert "USD per EUR" in route.clarify and "EUR per USD" in route.clarify


def test_a_single_currency_still_returns_all_of_its_quotes():
    options = one(interpret("What is the exchange rate for the euro?"), "rates.latest")
    assert (options["base"], options["symbols"]) == ("EUR", [])


# ------------------------------------------------------------------- trade


@pytest.mark.parametrize(
    "question,reporter,partner,flow",
    [
        (
            "In 2022, what was the reported US-dollar value of Canada's crude petroleum "
            "exports under HS heading 2709 to the United States?",
            124,
            842,
            "X",
        ),
        (
            "What was the value, in US$ terms, of Canada's aluminium exports to the "
            "United States in 2019?",
            124,
            842,
            "X",
        ),
        (
            "What was the reported US-dollar value of Canada's exports to Japan in 2021?",
            124,
            392,
            "X",
        ),
        (
            "What was the reported euro value of Germany's pharmaceutical exports to "
            "Japan in 2021?",
            276,
            392,
            "X",
        ),
        (
            "What was the reported dollar value of Mexico's exports to Canada in 2020?",
            484,
            124,
            "X",
        ),
        # The country named only as the unit of account is not a trade party.
        (
            "What was the reported US dollar value of US exports of machinery to Canada in 2022?",
            842,
            124,
            "X",
        ),
        (
            "What was the US-dollar value of US imports from Canada in 2022?",
            842,
            124,
            "M",
        ),
        (
            "What was the US-dollar value of Canada's imports from Japan in 2020?",
            124,
            392,
            "M",
        ),
        # A value asked for in a currency is still a trade figure, not a rate.
        (
            "In 2021, how much were Canada's crude petroleum exports to the United "
            "States worth, in US dollars?",
            124,
            842,
            "X",
        ),
        (
            "How many US dollars were Canada's exports to Japan worth in 2021?",
            124,
            392,
            "X",
        ),
    ],
)
def test_a_reported_trade_figure_keeps_the_reporter_and_flow_it_names(
    question, reporter, partner, flow
):
    assert trade(interpret(question)) == (reporter, partner, flow)


@pytest.mark.parametrize(
    "window",
    [
        "between January 2 and January 8, 2024",
        "from January 2, 2024 to January 8, 2024",
        "between 2024-01-02 and 2024-01-08",
    ],
)
def test_date_range_does_not_erase_currency_direction(window):
    route = interpret(f"Show USD to EUR reference rates {window}.")
    options = one(route, "rates.range")
    assert options["base"] == "USD" and options["symbols"] == ["EUR"]
    assert options["start_date"] == "2024-01-02" and options["end_date"] == "2024-01-08"
