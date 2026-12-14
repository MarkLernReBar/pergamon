import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.banks import BankQuery
from pergamon.config import Settings
from pergamon.intents import Route
from pergamon.intents.finance import interpret


@pytest.fixture(scope="module")
def registry():
    settings = Settings(env="development", min_host_interval_seconds=0, request_timeout_seconds=2)
    with TestClient(create_app(settings)) as api:
        yield api.app.state.registry


def assert_bound(route: Route, registry) -> None:
    assert bool(route.calls) or bool(route.clarify) or bool(route.unsupported)
    assert len(route.calls) <= 3 and len(route.alternatives) <= 1
    for record in [*route.calls, *route.alternatives]:
        adapter = registry.get(record.provider)
        adapter.capability(record.capability).input_model.model_validate(record.options)


def one(route: Route | None, capability: str) -> dict:
    assert route is not None and route.calls, route
    matches = [call for call in route.calls if call.capability == capability]
    assert len(matches) == 1, [call.capability for call in route.calls]
    return matches[0].options


def test_world_bank_labor_force_unemployed_percentage():
    route = interpret("World Bank: What percent of Italy's labor force was unemployed in 2019?")
    options = one(route, "indicators.series")
    assert options["country"] == "IT" and options["indicator"] == "SL.UEM.TOTL.ZS"
    assert options["year"] == 2019


ROUTES = [
    "Where is First Citizens Bank headquartered?",
    "Which bank has FDIC certificate 3510?",
    "How many branches does First Citizens Bank have?",
    "List branch offices for certificate 3510",
    "FDIC financials for certificate 3510 as of 2024-03-31",
    "First Citizens Bank financial report for Q1 2024",
    "Which banks are headquartered in Texas?",
    "What are the 5 largest banks in California?",
    "Largest bank in the US",
    "Smallest banks in Ohio",
    "Is Zions Bancorporation still active?",
    "What is the national debt on March 3, 2024?",
    "What was the US national debt in 2023?",
    "National debt since 2020",
    "Treasury reporting rate of exchange for Canada in Q1 2024",
    "Treasury reporting rate of exchange for Japan in 2023",
    "Average interest rate on Treasury securities in 2023",
    "Treasury bill rates in December 2023",
    "US unemployment rate in 2024",
    "US CPI from 2015 to 2023",
    "BLS series LNS14000000 from 2010 to 2019",
    "US CPI from 2000 to 2023",
    "Germany government debt in 2022",
    "France government debt as a percent of GDP in 2022",
    "Greece inflation in 2022",
    "Germany CPI in 2023",
    "Euro area inflation in 2023",
    "EU inflation in 2023",
    "US GDP per capita in 2023",
    "Nigeria inflation in 2023",
    "Japan government debt",
    "UK national debt",
    "World Bank indicator NY.GDP.MKTP.CD for Kenya",
    "US government debt as a percent of GDP",
    "US imports from China in 2023",
    "China's exports to the US in 2023",
    "US trade deficit with China in 2023",
    "US imports of cars from Germany in 2023",
    "US imports of HS 8703 from Germany in 2023",
    "What was the euro to dollar exchange rate on March 3, 2024?",
    "EUR/USD daily rates in January 2024",
    "Convert 100 euros to dollars",
    "USD to JPY on 2024-01-02",
    "How much is $100 in euros?",
    "How many dollars is 50 euros?",
    "What is the exchange rate for the euro?",
]


@pytest.mark.parametrize("question", ROUTES)
def test_generated_calls_validate_against_the_real_registry(question, registry):
    route = interpret(question)
    assert route is not None, question
    assert_bound(route, registry)
    json.dumps(route.model_dump(mode="json"))


def test_fdic_name_search_carries_subject_and_uniqueness():
    route = interpret("Where is First Citizens Bank headquartered?")
    options = one(route, "institutions.search")
    assert options["name"] == "First Citizens Bank"
    assert route.subject == "First Citizens Bank" and route.unique


def test_fdic_certificate_lookup_uses_the_identifier():
    route = interpret("Which bank has FDIC certificate 3510?")
    assert one(route, "institutions.get") == {"cert": 3510}


def test_fdic_branches_by_certificate_are_a_direct_lookup():
    route = interpret("List branch offices for certificate 3510")
    assert one(route, "locations.search")["cert"] == 3510
    assert route.kind == "lookup"


def test_fdic_branches_by_name_require_a_related_search():
    route = interpret("How many branches does First Citizens Bank have?")
    assert route.kind == "related" and route.unique
    assert one(route, "institutions.search")["name"] == "First Citizens Bank"


def test_fdic_financials_by_certificate_and_date():
    route = interpret("FDIC financials for certificate 3510 as of 2024-03-31")
    assert one(route, "financials.get") == {"cert": 3510, "report_date": "2024-03-31"}


def test_fdic_financials_by_name_require_a_related_search():
    route = interpret("First Citizens Bank financial report for Q1 2024")
    assert route.kind == "related"
    assert one(route, "institutions.search")["name"] == "First Citizens Bank"


def test_fdic_status_checks_active_and_inactive_records():
    route = interpret("Is Zions Bancorporation still active?")
    states = [call.options["active"] for call in route.calls]
    assert states == [True, False]


def test_fdic_state_list_and_stated_limit():
    route = interpret("What are the 5 largest banks in California?")
    options = one(route, "institutions.search")
    assert options["state"] == "CA" and options["limit"] == 5
    assert options["sort_by"] == "ASSET" and options["sort_order"] == "DESC"
    assert route.limit == 5


def test_fdic_singular_superlative_means_one_institution():
    route = interpret("Largest bank in the US")
    options = one(route, "institutions.search")
    assert options["limit"] == 1 and options["sort_order"] == "DESC"
    assert route.limit == 1


def test_fdic_smallest_sorts_ascending():
    route = interpret("Smallest banks in Ohio")
    assert one(route, "institutions.search")["sort_order"] == "ASC"


def test_treasury_debt_single_day_has_a_business_day_alternative():
    route = interpret("What is the national debt on March 3, 2024?")
    options = one(route, "debt_to_penny.series")
    assert options["start_date"] == options["end_date"] == "2024-03-03"
    assert options["sort"] == "-record_date"
    assert route.alternatives and route.alternatives[0].options["end_date"] == "2024-03-04"


def test_treasury_debt_year_is_a_full_year_range():
    route = interpret("What was the US national debt in 2023?")
    options = one(route, "debt_to_penny.series")
    assert (options["start_date"], options["end_date"]) == ("2023-01-01", "2023-12-31")


def test_treasury_debt_without_a_date_asks_for_the_latest_window():
    route = interpret("How much is the national debt?")
    options = one(route, "debt_to_penny.series")
    assert options["sort"] == "-record_date"
    span = date.fromisoformat(options["end_date"]) - date.fromisoformat(options["start_date"])
    assert span == timedelta(days=7)


def test_treasury_exchange_rate_uses_quarter_end_and_country_label():
    route = interpret("Treasury reporting rate of exchange for Canada in Q1 2024")
    options = one(route, "rates_of_exchange.series")
    assert options["start_date"] == options["end_date"] == "2024-03-31"
    assert options["country"] == "Canada"


def test_treasury_interest_rates_are_monthly_ranges():
    route = interpret("Average interest rate on Treasury securities in 2023")
    options = one(route, "avg_interest_rates.series")
    assert (options["start_date"], options["end_date"]) == ("2023-01-01", "2023-12-31")


def test_bls_phrase_and_year_are_preserved():
    route = interpret("US unemployment rate in 2024")
    options = one(route, "series.observations")
    assert options["series_ids"] == ["LNS14000000"]
    assert (options["start_year"], options["end_year"]) == (2024, 2024)


def test_bls_series_id_and_range_are_preserved():
    route = interpret("BLS series LNS14000000 from 2010 to 2019")
    options = one(route, "series.observations")
    assert options["series_ids"] == ["LNS14000000"]
    assert (options["start_year"], options["end_year"]) == (2010, 2019)


def test_bls_long_range_is_split_into_ten_year_requests():
    route = interpret("US CPI from 2000 to 2023")
    spans = [(call.options["start_year"], call.options["end_year"]) for call in route.calls]
    assert spans == [(2000, 2009), (2010, 2019), (2020, 2023)]


def test_eurostat_government_debt_selects_the_debt_measure():
    route = interpret("Germany government debt in 2022")
    options = one(route, "macro.dataset")
    assert options["dataset"] == "gov_10dd_edpt1"
    assert options["geo"] == "DE" and options["time"] == "2022"
    assert options["filters"]["na_item"] == "GD"
    assert options["filters"]["sector"] == "S13"


def test_eurostat_government_debt_unit_is_preserved():
    route = interpret("France government debt as a percent of GDP in 2022")
    assert one(route, "macro.dataset")["filters"]["unit"] == "PC_GDP"


def test_eurostat_hicp_uses_national_geo_code():
    route = interpret("Greece inflation in 2022")
    options = one(route, "cost_of_living.index")
    assert options["countries"] == ["EL"] and options["year"] == 2022


def test_world_bank_indicator_and_country_are_exact():
    route = interpret("US GDP per capita in 2023")
    options = one(route, "indicators.series")
    assert options["country"] == "US" and options["indicator"] == "NY.GDP.PCAP.CD"


def test_world_bank_accepts_an_explicit_indicator_code():
    route = interpret("World Bank indicator NY.GDP.MKTP.CD for Kenya")
    options = one(route, "indicators.series")
    assert options["country"] == "KE" and options["indicator"] == "NY.GDP.MKTP.CD"


def test_world_bank_government_debt_is_a_share_of_gdp():
    route = interpret("Japan government debt")
    assert one(route, "indicators.series")["indicator"] == "GC.DOD.TOTL.GD.ZS"


def test_comtrade_direction_sets_reporter_and_partner():
    route = interpret("US imports from China in 2023")
    options = one(route, "trade.preview")
    assert (options["reporter_code"], options["partner_code"]) == (842, 156)
    assert options["flow"] == "M" and options["cmd_code"] == "TOTAL"


def test_comtrade_reversed_direction_keeps_the_subject():
    route = interpret("China's exports to the US in 2023")
    options = one(route, "trade.preview")
    assert (options["reporter_code"], options["partner_code"]) == (156, 842)
    assert options["flow"] == "X"


def test_comtrade_deficit_requests_both_flows():
    route = interpret("US trade deficit with China in 2023")
    flows = sorted(call.options["flow"] for call in route.calls)
    assert flows == ["M", "X"]
    assert {call.options["partner_code"] for call in route.calls} == {156}


def test_comtrade_hs_chapter_and_code_are_preserved():
    chapter = one(interpret("US imports of cars from Germany in 2023"), "trade.preview")
    code = one(interpret("US imports of HS 8703 from Germany in 2023"), "trade.preview")
    assert chapter["cmd_code"] == "87" and code["cmd_code"] == "8703"


def test_fx_pair_preserves_base_and_quote():
    route = interpret("Convert 100 euros to dollars")
    options = one(route, "rates.latest")
    assert options["base"] == "EUR" and options["symbols"] == ["USD"]


def test_fx_amount_attaches_to_the_base_currency():
    route = interpret("How many dollars is 50 euros?")
    options = one(route, "rates.latest")
    assert options["base"] == "EUR" and options["symbols"] == ["USD"]


def test_fx_dated_range_and_weekend_alternative():
    route = interpret("What was the euro to dollar exchange rate on March 3, 2024?")
    options = one(route, "rates.range")
    assert options["start_date"] == options["end_date"] == "2024-03-03"
    assert route.alternatives and route.alternatives[0].capability == "rates.range"


def test_fx_single_currency_returns_all_quotes():
    route = interpret("What is the exchange rate for the euro?")
    options = one(route, "rates.latest")
    assert options["base"] == "EUR" and options["symbols"] == []


CLARIFY = [
    "Financial report for First Citizens Bank",
    "First Citizens Bank financial report for 2024",
    "First Citizens Bank financial report for March 15, 2024",
    "Which bank is headquartered in Sioux Falls?",
    "Treasury rate of exchange",
    "What is the exchange rate?",
    "Imports from China in 2023",
    "GDP in 2023",
    "What is the government debt in 2023?",
]


@pytest.mark.parametrize("question", CLARIFY)
def test_missing_inputs_are_named_not_defaulted(question):
    route = interpret(question)
    assert route is not None and route.clarify, question
    assert not route.calls


UNSUPPORTED = [
    "Should I buy Tesla stock?",
    "Will inflation rise next year?",
    "Is Tesla a good investment?",
    "Is my credit union FDIC insured?",
    "Banks with more than $10 billion in assets",
    "10-year Treasury yield today",
    "US imports in 2015",
    "US imports of services from Canada in 2023",
    "Japan government debt in dollars",
    "EUR/USD since 2020",
    "USD to JPY on 1998-12-31",
]


@pytest.mark.parametrize("question", UNSUPPORTED)
def test_genuine_limits_are_explained(question):
    route = interpret(question)
    assert route is not None and route.unsupported, question
    assert not route.calls


NOT_FINANCE = [
    "Where is the food bank in Austin?",
    "Blood bank hours in Denver",
    "Trade register for Delaware companies",
    "City permits in Chicago",
    "Where is Apple headquartered?",
    "What is the stock price of Tesla?",
    "Bitcoin price today",
    "What is the S&P 500?",
    "Will it rain tomorrow?",
    "https://example.com/bank",
    "What is GDP?",
    "What is the FDIC?",
    "What is a central bank?",
    "Bank of England interest rate",
    "What is a bank account?",
]


@pytest.mark.parametrize("question", NOT_FINANCE)
def test_unrelated_or_general_questions_fall_through(question):
    assert interpret(question) is None


def test_stated_count_is_clamped_to_the_source_maximum():
    route = interpret("List 500 banks in Texas")
    options = one(route, "institutions.search")
    assert options["limit"] == 100 and route.limit == 100


def test_no_calls_are_emitted_without_a_route():
    assert interpret("") is None
    assert interpret("   ") is None


def test_named_bank_phrase_survives_a_leading_pronoun():
    route = interpret("Show me First Citizens Bank headquarters")
    assert one(route, "institutions.search")["name"] == "First Citizens Bank"


def test_single_unnamed_bank_with_a_state_is_not_a_state_list():
    route = interpret("Is the bank headquartered in Sioux Falls, South Dakota still active?")
    assert route is not None and route.clarify
    assert not route.calls


def test_asset_ranking_uses_the_available_sort():
    route = interpret("Which banks have the most total assets?")
    options = one(route, "institutions.search")
    assert options["sort_by"] == "ASSET" and options["sort_order"] == "DESC"


def test_bare_year_range_is_preserved():
    route = interpret("US CPI for 2020-2023")
    options = one(route, "series.observations")
    assert (options["start_year"], options["end_year"]) == (2020, 2023)


def test_asset_threshold_is_not_silently_dropped():
    route = interpret("Banks in Texas with $10B in assets")
    assert route is not None and route.unsupported
    assert not route.calls


def test_a_named_bank_is_bound_to_one_institution():
    route = interpret(
        "Sutton Bank is a community bank headquartered in Attica, Ohio. "
        "What US bank certificate number does it operate under?"
    )
    assert isinstance(route, BankQuery)
    assert route.subject == "Sutton Bank" and route.unique
    assert route.head_city == "Attica" and route.head_state == "OH"
    assert one(route, "institutions.search")["state"] == "OH"


def test_a_full_legal_name_is_not_truncated_at_bank():
    route = interpret(
        "How much did First-Citizens Bank & Trust Company report in total assets, "
        "in thousands of dollars, for the quarterly report dated March 31, 2024?"
    )
    assert isinstance(route, BankQuery)
    assert route.subject == "First-Citizens Bank & Trust Company"
    assert route.wants == "financials" and route.metric == "total_assets"
    assert route.report_date == date(2024, 3, 31)


def test_a_branch_state_is_not_used_to_filter_the_head_office():
    route = interpret(
        "First Internet Bank of Indiana lists a branch in Tempe, Arizona. "
        "What is the full street address given for that branch?"
    )
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert route.head_state is None
    assert route.branch_city == "Tempe" and route.branch_state == "AZ"
    assert "state" not in one(route, "institutions.search")


def test_a_bank_named_in_quotes_keeps_its_clean_name():
    route = interpret(
        "A listing of Nebraska banks named 'First State Bank' turns up several "
        "separately chartered institutions. What is the US bank certificate number "
        "of the one headquartered in Loomis, Nebraska?"
    )
    assert isinstance(route, BankQuery)
    assert route.subject == "First State Bank"
    assert route.head_city == "Loomis" and route.head_state == "NE"


def test_rssd_questions_select_the_registered_identifier():
    route = interpret(
        "What Federal Reserve RSSD identifier is registered for Simmons Bank, "
        "the Arkansas bank headquartered in Pine Bluff?"
    )
    assert isinstance(route, BankQuery) and route.rssd
    assert route.head_city == "Pine Bluff" and route.head_state == "AR"


def test_a_single_office_question_uses_its_head_office_state():
    route = interpret(
        "The State Bank of Wynnewood in Oklahoma operates a single branch office. "
        "What street address is listed for that branch?"
    )
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert route.head_state == "OK" and route.branch_city is None


@pytest.mark.parametrize(
    "question,base,quote",
    [
        (
            "On January 2, 2024, how many Japanese yen did one U.S. dollar buy "
            "at the daily reference rate?",
            "USD",
            "JPY",
        ),
        ("How many euros would one U.S. dollar have bought on March 15, 2023?", "USD", "EUR"),
        ("On October 15, 2021, how many U.S. dollars did one euro cost?", "EUR", "USD"),
    ],
)
def test_a_rate_asked_from_the_reference_currency_sets_the_base(question, base, quote):
    options = one(interpret(question), "rates.range")
    assert options["base"] == base and options["symbols"] == [quote]


def test_population_uses_the_development_indicator_series():
    options = one(
        interpret(
            "What was Japan's total population in 2020 according to international "
            "development indicators?"
        ),
        "indicators.series",
    )
    assert options == {"country": "JP", "indicator": "SP.POP.TOTL", "per_page": 100, "year":2020}


def test_a_repeated_country_alias_does_not_become_a_partner():
    options = one(
        interpret(
            "In 2023, what was the total value, in U.S. dollars, of United States imports "
            "of machinery and mechanical appliances under Harmonized System chapter 84, "
            "counted across all partner countries?"
        ),
        "trade.preview",
    )
    assert options["reporter_code"] == 842 and options["partner_code"] == 0
    assert options["cmd_code"] == "84"


def test_month_and_treasury_security_are_qualified_before_slicing():
    from pergamon.intent import interpret as route_question

    treasury = route_question("What interest rate applied to US Treasury notes in July 2021?")
    assert treasury and treasury.calls[0].provider == "treasury-fiscaldata"
    assert treasury.calls[0].match_title == "Treasury Notes"
    labor = route_question("What was the US unemployment rate for February 2022?")
    assert labor and labor.calls[0].match_title == "February 2022"
