from datetime import date

import pytest

from pergamon.intents.finance import interpret


def first_call(question: str):
    route = interpret(question)
    assert route is not None and route.calls, route
    return route.calls[0]


@pytest.mark.parametrize(
    ("question", "base", "quote"),
    [
        ("How many Danish kroner did one euro buy on 3 March 2010?", "EUR", "DKK"),
        ("What was the ECB rate for Norwegian kroner per US dollar on 9 May 2006?", "USD", "NOK"),
        ("How many Icelandic kronur did one euro buy on 12 June 2014?", "EUR", "ISK"),
        ("How many Brazilian reais did one euro buy on 4 April 2013?", "EUR", "BRL"),
    ],
)
def test_plural_currency_names_select_the_quoted_currency(question, base, quote):
    options = first_call(question).options
    assert (options["base"], options["symbols"]) == (base, [quote])


def test_a_final_day_of_a_year_is_a_single_dated_value():
    call = first_call(
        "What was total US public debt outstanding on the last day of 2003, per Debt to the Penny?"
    )
    assert call.capability == "debt_to_penny.series"
    assert call.options["start_date"] == call.options["end_date"] == "2003-12-31"
    assert date.fromisoformat(call.options["end_date"]).year == 2003


def test_plural_rates_of_exchange_use_the_treasury_series():
    call = first_call(
        "What did the US Treasury list in its quarterly rates of exchange for Mexican pesos "
        "on 31 March 2009?"
    )
    assert call.capability == "rates_of_exchange.series"
    assert call.options["country"] == "Mexico"
    assert call.options["end_date"] == "2009-03-31"


def test_share_of_population_online_is_the_internet_use_indicator():
    call = first_call(
        "What share of Chile's population used the internet in 2010, according to the World Bank?"
    )
    assert call.provider == "worldbank"
    assert call.options["indicator"] == "IT.NET.USER.ZS"
    assert call.options["country"] == "CL"


def test_population_shares_by_group_still_ask_which_share():
    route = interpret(
        "What percentage of Chile's population is urban, according to the World Bank?"
    )
    assert route is not None and route.calls[0].options["indicator"] == "SP.URB.TOTL.IN.ZS"
    route = interpret("What share of Chile's population was there in 2010, per the World Bank?")
    assert route is not None and route.clarify


def test_gdp_change_is_the_growth_rate_not_the_dollar_level():
    call = first_call("By how much did Spain's real GDP change in 2012, per the World Bank?")
    assert call.options["indicator"] == "NY.GDP.MKTP.KD.ZG"
    level = first_call("What was Spain's GDP in 2012 according to the World Bank?")
    assert level.options["indicator"] == "NY.GDP.MKTP.CD"


def test_a_constant_price_gdp_level_is_not_answered_with_current_dollars():
    route = interpret("What was Spain's real GDP in 2012, according to the World Bank?")
    assert route is not None and not route.calls and route.clarify
