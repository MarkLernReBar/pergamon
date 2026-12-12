from __future__ import annotations

import asyncio

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents.organizations import interpret


@pytest.fixture(scope="module")
def registry():
    def reject(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected network call: {request.url}")

    app = create_app(
        Settings(env="development", min_host_interval_seconds=0, request_timeout_seconds=2),
        http_transport=httpx.MockTransport(reject),
        resolve_dns=False,
    )
    yield app.state.registry
    asyncio.run(app.state.http.close())
    asyncio.run(app.state.cache.close())


def route_for(question: str):
    route = interpret(question)
    assert route is not None, question
    return route


def one_call(question: str):
    route = route_for(question)
    assert len(route.calls) == 1, question
    return route, route.calls[0]


def assert_valid(registry, route) -> None:
    for item in route.calls + route.alternatives:
        registry.validate(item)


@pytest.mark.parametrize(
    ("question", "provider", "capability", "options"),
    [
        ("LEI 254900YFHJQF7IGH6V15", "gleif", "lei-records.get",
         {"lei": "254900YFHJQF7IGH6V15"}),
        ("SIREN 180089047", "fr-recherche-entreprises", "companies.get",
         {"siren": "180089047"}),
        ("SIRET 18008904700012", "fr-recherche-entreprises", "companies.get",
         {"siren": "180089047"}),
        ("organisasjonsnummer 923 609 016", "brreg-enhetsregisteret", "companies.get",
         {"organisation_number": "923609016"}),
        ("CNPJ 00.000.000/0001-91", "brasilapi", "companies.get",
         {"cnpj": "00000000000191"}),
        ("VAT number IE6388047V", "eu-vies", "companies.vat_check",
         {"country_code": "IE", "vat_number": "6388047V"}),
        ("EIN 13-1684331", "propublica-nonprofits", "organizations.get",
         {"ein": "131684331"}),
        ("UK registered charity number 202918", "uk-findthatcharity", "organizations.get",
         {"orgid": "GB-CHC-202918"}),
        ("charity number, address and status for 202918", "uk-findthatcharity",
         "organizations.get", {"orgid": "GB-CHC-202918"}),
        ("ROR ID 052gg0110", "ror", "organizations.get", {"ror_id": "052gg0110"}),
        ("https://ror.org/052gg0110", "ror", "organizations.get", {"ror_id": "052gg0110"}),
        ("ror.org/052gg0110", "ror", "organizations.get", {"ror_id": "052gg0110"}),
        ("Y-tunnus 0112038-9", "gleif", "lei-records.search",
         {"query": "0112038-9", "field": "fulltext"}),
    ],
)
def test_identifier_records(question, provider, capability, options) -> None:
    route, call = one_call(question)
    assert route.clarify is None and route.unsupported is None
    assert (call.provider, call.capability) == (provider, capability)
    for key, value in options.items():
        assert call.options[key] == value
    assert route.kind == "lookup"
    if provider == "uk-findthatcharity":
        (alternative,) = route.alternatives
        assert alternative.provider == "opencharities"
        assert alternative.capability == "organizations.get"
        assert alternative.options == {"orgid": "ew/" + options["orgid"].removeprefix("GB-CHC-")}
    else:
        assert route.alternatives == []


def test_identifier_wins_over_extra_fields() -> None:
    for question in (
        "What are the LEI, address, and jurisdiction for 254900YFHJQF7IGH6V15?",
        "Give me SIREN, address and status for 180 089 047.",
        "EIN, state and ruling date for 13-1684331",
        "CNPJ and address for 00.000.000/0001-91",
        "VAT number IE 638 804 7 V",
        "What is the VAT number of Google Ireland IE6388047V?",
        "organisasjonsnummer, address and status for 923 609 016",
        "business ID, address and status for 0112038-9",
        "EIN, state and ruling date for 131684331",
        "charity number, address and status for 202918",
    ):
        route = route_for(question)
        assert route.clarify is None and route.unsupported is None
        assert len(route.calls) == 1


def test_legal_name_searches_preserve_jurisdiction() -> None:
    route, call = one_call("What is the SIREN of Doctolib?")
    assert (call.provider, call.options) == (
        "fr-recherche-entreprises",
        {"query": "Doctolib"},
    )
    assert route.subject == "Doctolib"
    assert "France" not in call.options["query"]

    route, call = one_call("Find Equinor in Norway")
    assert (call.provider, call.options) == (
        "brreg-enhetsregisteret",
        {"name": "Equinor"},
    )
    assert route.subject == "Equinor"

    route, call = one_call("Find the Finnish company Nokia")
    assert (call.provider, call.options) == ("finland-prh", {"name": "Nokia"})

    route, call = one_call("Ford Foundation nonprofit in New York")
    assert (call.provider, call.options) == (
        "propublica-nonprofits",
        {"query": "Ford Foundation", "state": "NY"},
    )
    assert route.subject == "Ford Foundation"

    route, call = one_call("University of Oxford ROR ID")
    assert (call.provider, call.options) == ("ror", {"query": "University of Oxford"})
    assert route.subject == "University of Oxford"

    route, call = one_call("Find universities in Germany")
    assert (call.provider, call.options) == (
        "ror",
        {"query": "university", "country_code": "DE"},
    )
    assert route.subject is None

    route, call = one_call("Find 5 companies named Acme")
    assert (call.provider, call.options) == (
        "gleif",
        {"query": "Acme", "field": "entity.legalName"},
    )
    assert route.limit == 5
    assert route.subject == "Acme"


def test_us_nonprofit_and_uk_charity_forms(registry) -> None:
    for question in (
        "Ford Foundation, NY",
        "Ford Foundation (New York)",
        "New York-based Ford Foundation",
        "Ford Foundation of New York",
        "Ford Foundation, New York",
    ):
        route, call = one_call(question)
        assert call.provider == "propublica-nonprofits"
        assert call.options == {"query": "Ford Foundation", "state": "NY"}

    route, call = one_call("What is the EIN of Ford Foundation?")
    assert call.provider == "propublica-nonprofits"
    assert call.options == {"query": "Ford Foundation"}

    assert "charity number" in (route_for("UK charity named Oxfam").clarify or "")
    assert "US nonprofit" in (route_for("charity named Oxfam").clarify or "")
    for query, capability, inputs in (
        ("Scottish charity SC039042", "organizations.get", {"orgid": "sc/SC039042"}),
        ("Scottish charity named Oxfam", "organizations.search",
         {"country": "sc", "query": "Oxfam"}),
        ("Northern Ireland charity NIC101848", "organizations.get", {"orgid": "ni/101848"}),
    ):
        route, call = one_call(query)
        assert_valid(registry, route)
        assert call.provider == "opencharities"
        assert (call.capability, call.options) == (capability, inputs)
    assert "US IRS" in (route_for("Canadian nonprofit Acme").unsupported or "")
    assert "Companies House" in (
        route_for("UK Companies House number 12345678").unsupported or ""
    )
    assert "US nonprofit" in (route_for("Ford Foundation").clarify or "")


def test_general_legal_identity_without_source() -> None:
    cases = {
        "What is the legal name of Acme Holdings?": ("gleif", "lei-records.search"),
        "Registered address of Acme Inc.": ("gleif", "lei-records.search"),
        "What is the address of Acme Inc.?": ("gleif", "lei-records.search"),
        "Does Acme still exist?": ("gleif", "lei-records.search"),
        "What is the status of Acme Inc.?": ("gleif", "lei-records.search"),
        "Acme Inc.'s status": ("gleif", "lei-records.search"),
        "Where is Acme registered?": ("gleif", "lei-records.search"),
        "What jurisdiction is Acme Inc in?": ("gleif", "lei-records.search"),
        "What is the name of Acme Inc.?": ("gleif", "lei-records.search"),
        "Where does Equinor have its registered office?": ("gleif", "lei-records.search"),
        "Find the University of Oxford": ("ror", "organizations.search"),
        "Where is the University of Oxford?": ("ror", "organizations.search"),
        "Tell me about the University of Oxford": ("ror", "organizations.search"),
        "Is MIT in ROR?": ("ror", "organizations.search"),
        "What is MIT's ROR ID?": ("ror", "organizations.search"),
        "What is the org number of Equinor?": (
            "brreg-enhetsregisteret",
            "companies.search",
        ),
        "What is the business ID of Nokia?": ("finland-prh", "companies.search"),
        "Find Nokia in Finland": ("finland-prh", "companies.search"),
        "University College London": ("ror", "organizations.search"),
        "Max Planck Institute": ("ror", "organizations.search"),
        "US university MIT": ("ror", "organizations.search"),
        "German university TU Munich": ("ror", "organizations.search"),
    }
    for question, expected in cases.items():
        route, call = one_call(question)
        assert (call.provider, call.capability) == expected, question


def test_exact_name_uniqueness_and_limit() -> None:
    for question in (
        'Find the company named "Acme Holdings"',
        "Find the company named 'Acme Holdings'",
        "Find the company with the exact name Acme",
    ):
        route, call = one_call(question)
        expected = "Acme Holdings" if "Holdings" in question else "Acme"
        assert call.options["query"] == expected
        assert route.unique is True
        assert route.kind == "company"

    route, call = one_call("Find 3 companies named Acme")
    assert route.unique is False
    assert route.kind == "lookup"
    assert route.limit == 3

    route, _ = one_call("Show me the first five companies named Acme")
    assert route.limit == 5

    route, call = one_call("List 5 universities in Germany")
    assert call.options == {"query": "university", "country_code": "DE"}
    assert route.limit == 5


def test_names_preserve_case_and_punctuation() -> None:
    cases = {
        "What is the legal name of O'Reilly Media?": "O'Reilly Media",
        "What is the legal name of McDonald's?": "McDonald's",
        "Find the French company Doctolib": "Doctolib",
        "New York-based Ford Foundation": "Ford Foundation",
        "Ford Foundation nonprofit in New York": "Ford Foundation",
    }
    for question, expected in cases.items():
        route, call = one_call(question)
        assert route.subject == expected
        assert expected in call.options.values()
        assert "France" not in call.options.get("query", "")


def test_unrelated_and_other_domains_are_not_intercepted() -> None:
    for question in (
        "What is the weather in Oslo?",
        "Find software engineering jobs at the University of Oxford",
        "What is the FDIC certificate number for a bank in Ohio?",
        "Apply for a business license in Chicago",
        "Show me business licenses in Chicago",
        "Which government contracts did Acme win?",
        "What is the address of the Eiffel Tower?",
        "What is the capital of France?",
        "Apple stock price",
        "Who owns the copyright to this book?",
        "Who is the president of France?",
        "Who is the director of the British Museum?",
        "Latest news about Acme Inc.",
        "Acme Inc. revenue",
        "Legal name of the company at https://example.com",
        "What company makes the iPhone?",
    ):
        assert interpret(question) is None, question


def test_personal_and_ownership_requests_do_not_guess() -> None:
    for question in (
        "Who is the CEO of Microsoft?",
        "Who is the CEO of Acme Inc.?",
        "What is the parent company of Acme Inc.?",
        "Does Acme Inc. have branches?",
        "What is the employee count at Acme Inc.?",
        "Who founded Acme Inc.?",
    ):
        route = route_for(question)
        assert route.unsupported is not None, question
        assert route.calls == []


def test_missing_input_clarifies_specifically() -> None:
    cases = {
        "What is the LEI?": "LEI",
        "What is the SIREN?": "SIREN",
        "What is the VAT number?": "VAT",
        "What is the CNPJ?": "CNPJ",
        "What is the ROR ID?": "ROR",
        "What is the EIN?": "EIN",
        "What is the business ID?": "business ID",
        "What is the org number?": "organisation number",
        "Find the company": "company name",
        "What is the name of the charity?": "US nonprofit",
        "VAT number of Google Ireland": "VAT",
        "CNPJ of Petrobras": "CNPJ",
    }
    for question, fragment in cases.items():
        route = route_for(question)
        assert route.clarify is not None, question
        assert fragment in route.clarify, (question, route.clarify)
        assert route.calls == []


def test_bare_identifiers_need_context_or_a_check() -> None:
    assert interpret("What is 923609016?") is None
    assert interpret("Company 923609016") is None
    assert interpret("00000000000191") is None
    assert interpret("0112038-9") is None
    assert interpret("052gg0110") is None
    assert interpret("ABC00000000000000001") is None

    route, call = one_call("254900YFHJQF7IGH6V15")
    assert (call.provider, call.capability) == ("gleif", "lei-records.get")

    route, call = one_call("052gg0110 university")
    assert (call.provider, call.capability) == ("ror", "organizations.get")

    route, call = one_call("French company 180089047")
    assert (call.provider, call.capability) == (
        "fr-recherche-entreprises",
        "companies.get",
    )

    route, call = one_call("Norway company 923609016")
    assert (call.provider, call.capability) == (
        "brreg-enhetsregisteret",
        "companies.get",
    )

    route, call = one_call("0112038-9 Finland")
    assert (call.provider, call.capability) == ("gleif", "lei-records.search")


def test_ordinary_paraphrases() -> None:
    cases = {
        "ROR University of Oxford": ("ror", "organizations.search"),
        "GLEIF Apple Inc": ("gleif", "lei-records.search"),
        "ProPublica Ford Foundation": ("propublica-nonprofits", "organizations.search"),
        "Search the register for Acme": ("gleif", "lei-records.search"),
        "Look up Acme in GLEIF": ("gleif", "lei-records.search"),
        "Search ROR for University of Oxford": ("ror", "organizations.search"),
        "Look up Doctolib in the French company registry": (
            "fr-recherche-entreprises",
            "companies.search",
        ),
        "Search the Norwegian company register for Equinor": (
            "brreg-enhetsregisteret",
            "companies.search",
        ),
        "Equinor organisasjonsnummer": ("brreg-enhetsregisteret", "companies.search"),
        "Nokia Y-tunnus": ("finland-prh", "companies.search"),
        "MIT ROR": ("ror", "organizations.search"),
    }
    for question, expected in cases.items():
        route, call = one_call(question)
        assert (call.provider, call.capability) == expected, question


def test_scope_alternatives_and_call_bounds(registry) -> None:
    for question in (
        "What is the legal name of Acme Holdings?",
        "What is the SIREN of Doctolib?",
        "Find Equinor in Norway",
        "Find the Finnish company Nokia",
        "Ford Foundation in New York",
        "University of Oxford ROR ID",
    ):
        route = route_for(question)
        assert route.scope and len(route.scope) <= 70
        assert 1 <= len(route.calls) <= 3
        assert len({c.provider for c in route.calls + route.alternatives}) <= 3
        assert_valid(registry, route)

    route = route_for("Find the legal name of Acme Holdings?")
    assert route.alternatives
    assert route.alternatives[0].options == {
        "query": "Acme Holdings",
        "field": "fulltext",
    }

    route = route_for("What is the SIREN of Doctolib?")
    assert route.alternatives
    assert route.alternatives[0].provider == "gleif"
    assert route.alternatives[0].options["query"] == "Doctolib"

    route = route_for("SIREN 180089047")
    assert route.alternatives == []


def test_generated_calls_bind_to_the_real_registry(registry) -> None:
    questions = [
        "What is the LEI for Apple Inc?",
        "LEI 254900YFHJQF7IGH6V15",
        "SIREN 180089047",
        "What is the SIREN of Doctolib?",
        "organisasjonsnummer 923 609 016",
        "Find Equinor in Norway",
        "CNPJ 00.000.000/0001-91",
        "Find the Finnish company Nokia",
        "Y-tunnus 0112038-9",
        "VAT number IE6388047V",
        "EIN 13-1684331",
        "Ford Foundation nonprofit in New York",
        "UK registered charity number 202918",
        "ROR ID 052gg0110",
        "University of Oxford ROR ID",
        "Find universities in Germany",
        "What is the legal name of Acme Holdings?",
        "Find 3 companies named Acme",
        "Find the company with the exact name Acme",
    ]
    for question in questions:
        assert_valid(registry, route_for(question))


def test_registration_needs_a_jurisdiction_even_when_the_name_is_clear() -> None:
    for question in (
        "Is Bell Holdings registered?",
        "Find the registration number of Summit Systems Inc.",
        "Look up the registration details for Bell Holdings.",
    ):
        route = route_for(question)
        assert route.clarify and "jurisdiction" in route.clarify and not route.calls
    _, local = one_call("Look up the registration details for Bell Holdings in France.")
    assert local.provider == "fr-recherche-entreprises"
    _, global_search = one_call("Find the LEI for Bell Holdings.")
    assert global_search.provider == "gleif"
