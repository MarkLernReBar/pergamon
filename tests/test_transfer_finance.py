"""Banking and economics questions phrased in ways the lexicons do not list.

Each test uses a subject that no existing test or published answer key uses, so
it checks the rule rather than a remembered question.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx

from pergamon.banks import BankQuery, collect
from pergamon.config import WORLDBANK_TIMEOUT_SECONDS, Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route, call
from pergamon.intents.finance import _bank_name, interpret
from pergamon.providers.finance_sources import FDICAdapter, FDICLocationsOptions
from pergamon.providers.registries import (
    WorldBankAdapter,
    WorldBankSeriesOptions,
)
from pergamon.research import Record
from pergamon.run import Pick

# ------------------------------------------------------------------- bank names


def test_a_lowercase_institution_word_after_a_name_belongs_to_the_name():
    route = interpret(
        "What is the FDIC certificate number of the Farmers & Merchants bank in Lodi, California?"
    )
    assert isinstance(route, BankQuery)
    assert route.subject == "Farmers & Merchants"
    assert route.head_city == "Lodi" and route.head_state == "CA"


def test_a_name_with_two_connector_words_is_one_name():
    assert _bank_name("What is the address of Bank of the Sierra's office?") == "Bank of the Sierra"


def test_the_first_word_of_a_phrase_is_not_a_bank_name():
    assert _bank_name("Largest bank in the US") is None
    assert _bank_name("Smallest bank in Texas") is None


# ---------------------------------------------------------------- office places


def test_an_office_place_is_not_the_head_office():
    route = interpret(
        "What street address does the FDIC list for Bank of the Sierra's office in "
        "Porterville, California?"
    )
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert route.subject == "Bank of the Sierra"
    assert (route.branch_city, route.branch_state) == ("Porterville", "CA")
    assert route.head_city is None and route.head_state is None
    assert route.state_hint == "CA" and not route.main_office
    assert "state" not in route.calls[0].options


def test_a_branch_place_before_the_word_branch_is_still_the_branch_place():
    route = interpret("Where in Sitka, Alaska does Denali State Bank operate a branch?")
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert (route.branch_city, route.branch_state) == ("Sitka", "AK")
    assert route.head_state is None


def test_a_place_after_the_words_based_in_stays_the_head_office():
    route = interpret(
        "What is the street address of the main office of Mechanics Bank, based in Richmond, "
        "California?"
    )
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert route.main_office and route.branch_city is None
    assert route.head_state == "CA"


def test_an_address_with_no_place_asks_for_the_main_office():
    route = interpret("What address does the FDIC list for Mechanics Bank?")
    assert isinstance(route, BankQuery) and route.wants == "branches" and route.main_office


def test_a_branch_count_does_not_become_a_main_office_lookup():
    route = interpret("How many branches does Mechanics Bank have?")
    assert isinstance(route, BankQuery) and route.wants == "branches"
    assert not route.main_office


# --------------------------------------------------------------- bank collection


def _bank(cert: int, title: str, city: str, state: str) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:{cert}",
            kind="organization",
            title=title,
            identifiers={"fdic_cert": str(cert)},
            facts={"headquarters": f"{city}, {state}"},
        ),
    )


def _office(cert: int, office_id: str, address: str, *, main: bool = False) -> Pick:
    return Pick(
        0,
        Record(
            id=f"fdic-banks:location:{cert}:{office_id}",
            kind="place",
            title="Office",
            identifiers={"fdic_cert": str(cert), "office_id": office_id},
            facts={
                "address": address,
                "place_type": "bank main office" if main else "bank branch",
            },
        ),
    )


class _Run:
    def __init__(self, pages: list[list[Pick]]) -> None:
        self.pages = list(pages)
        self.notes: list[tuple[str, bool]] = []
        self.report = SimpleNamespace(sources=[])

    async def read(self, call, size: int = 10, *, columns: tuple[str, ...] = ()):
        self.report.sources.append(SimpleNamespace(next_call=None))
        return self.pages.pop(0) if self.pages else []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


def _query(subject: str, **fields) -> BankQuery:
    return BankQuery(
        calls=[call("fdic-banks", "institutions.search", name=subject, limit=20)],
        subject=subject,
        wants="branches",
        **fields,
    )


async def test_the_main_office_is_the_one_the_register_flags():
    bank = _bank(900, "Harbor Savings Bank", "Astoria", "OR")
    run = _Run(
        [
            [bank],
            [bank],
            [
                _office(900, "1", "10 Pier St, Seaside, OR, 97138"),
                _office(900, "2", "1 Main St, Astoria, OR, 97103", main=True),
            ],
        ]
    )
    rows = await collect(run, _query("Harbor Savings Bank", main_office=True))
    assert [row.fields["address"].value for row in rows] == ["1 Main St, Astoria, OR, 97103"]


async def test_a_same_named_bank_is_chosen_by_state_only_with_a_flagged_note():
    run = _Run(
        [
            [
                _bank(1, "Lakeshore Bank", "Duluth", "MN"),
                _bank(2, "Lakeshore Bank", "Racine", "WI"),
            ],
            [_bank(2, "Lakeshore Bank", "Racine", "WI")],
            [_office(2, "7", "5 Dock Rd, Kenosha, WI, 53140")],
        ]
    )
    rows = await collect(
        run, _query("Lakeshore Bank", branch_city="Kenosha", branch_state="WI", state_hint="WI")
    )
    assert [row.fields["address"].value for row in rows] == ["5 Dock Rd, Kenosha, WI, 53140"]
    assert any("share this name" in note and incomplete for note, incomplete in run.notes)


async def test_same_named_banks_without_a_state_hint_stay_ambiguous():
    run = _Run(
        [
            [
                _bank(1, "Lakeshore Bank", "Duluth", "MN"),
                _bank(2, "Lakeshore Bank", "Racine", "WI"),
            ]
        ]
    )
    rows = await collect(run, _query("Lakeshore Bank", branch_city="Kenosha"))
    assert len(rows) == 2
    assert all(row.fields["name"].confidence == "candidate" for row in rows)


# ---------------------------------------------------------- Treasury, economics


def _options(route: Route | None) -> dict:
    assert route is not None and len(route.calls) == 1
    return dict(route.calls[0].options)


def test_a_treasury_security_is_named_by_its_published_description():
    route = interpret(
        "What average interest rate did Treasury Floating Rate Notes carry at the end of "
        "March 2020?"
    )
    assert route is not None
    assert route.calls[0].match_title == "Floating Rate Notes"
    route = interpret("What was the average interest rate on TIPS in June 2019?")
    assert route is not None
    assert route.calls[0].match_title == "Treasury Inflation-Protected"
    assert interpret("Average interest rate on Treasury notes in 2018") is not None


def test_a_foreign_currency_names_the_treasury_rate_even_beside_the_us_name():
    route = interpret(
        "What exchange rate did the U.S. Treasury publish for the Japanese yen for the "
        "quarter ending 30 June 2018?"
    )
    assert _options(route)["country"] == "Japan"
    assert _options(route)["start_date"] == "2018-06-30"


def test_treasury_uses_its_own_country_labels():
    route = interpret(
        "What reporting rate of exchange did the Treasury publish for the South Korean won "
        "for the quarter ending 30 September 2017?"
    )
    assert _options(route)["country"] == "Korea"


def test_a_treasury_rate_quoted_only_for_the_dollar_is_still_unsupported():
    route = interpret(
        "What exchange rate did the U.S. Treasury publish for the U.S. dollar in March 2018?"
    )
    assert route is not None and route.unsupported


def test_a_head_count_question_is_the_population_indicator():
    route = interpret("How many people lived in Ghana in 2012, according to the World Bank?")
    assert _options(route)["indicator"] == "SP.POP.TOTL"
    assert _options(route)["country"] == "GH" and _options(route)["year"] == 2012


def test_a_share_of_population_in_a_group_is_not_the_total_population():
    route = interpret(
        "What share of Peru's population lived in rural areas in 1995, per World Bank?"
    )
    assert _options(route)["indicator"] == "SP.RUR.TOTL.ZS"
    route = interpret("How many people lived in urban areas in Chile in 2010, World Bank data?")
    assert _options(route)["indicator"] == "SP.URB.TOTL"
    route = interpret("How many women lived in Chile in 2010 according to the World Bank?")
    assert _options(route)["indicator"] == "SP.POP.TOTL.FE.IN"


def test_a_qualified_measure_uses_its_published_variant():
    route = interpret("What was female life expectancy in Japan in 2005, per the World Bank?")
    assert _options(route)["indicator"] == "SP.DYN.LE00.FE.IN"


def test_a_subset_without_a_published_variant_is_not_answered_with_the_total():
    route = interpret("What share of Italy's population was aged 65 or over in 2010, World Bank?")
    assert route is not None and route.clarify and not route.calls
    route = interpret("What was urban GDP in Poland in 2010 according to the World Bank?")
    assert route is not None and route.clarify and not route.calls
    route = interpret("What share of Peru's population was there in 1995, per the World Bank?")
    assert route is not None and route.clarify and not route.calls


# ------------------------------------------------------------------- adapters


async def test_world_bank_reads_get_the_publishers_real_latency(settings):
    seen: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=[{"page": 1, "pages": 1, "total": 1}, [{"value": 1}]])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        await WorldBankAdapter(http).execute(
            "indicators.series",
            WorldBankSeriesOptions(country="GH", indicator="SP.POP.TOTL", year=2012),
            request_id="t",
        )
    finally:
        await http.close()
    assert seen == [WORLDBANK_TIMEOUT_SECONDS]


async def test_the_register_main_office_flag_reaches_the_place_record(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "MAINOFF" in request.url.params["fields"]
        rows = [
            {"data": {"ID": "1", "CERT": "9", "NAME": "X", "ADDRESS": "1 A St", "CITY": "Q",
                      "STALP": "OR", "ZIP": "97000", "MAINOFF": 1}},
            {"data": {"ID": "2", "CERT": "9", "NAME": "X", "ADDRESS": "2 B St", "CITY": "Q",
                      "STALP": "OR", "ZIP": "97000", "MAINOFF": 0}},
        ]
        return httpx.Response(200, json={"meta": {"total": 2}, "data": rows})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await FDICAdapter(http).execute(
            "locations.search", FDICLocationsOptions(cert=9), request_id="t"
        )
    finally:
        await http.close()
    assert [place.place_type for place in result.primitives] == [
        "bank main office",
        "bank branch",
    ]


def test_explicit_operator_timeout_wins_for_slow_indicators(monkeypatch):
    monkeypatch.delenv("PERGAMON_REQUEST_TIMEOUT_SECONDS", raising=False)
    assert Settings(_env_file=None).timeout_for("worldbank") == WORLDBANK_TIMEOUT_SECONDS
    assert Settings(request_timeout_seconds=9).timeout_for("worldbank") == 9
    assert Settings(_env_file=None).timeout_for("greenhouse") == 20
