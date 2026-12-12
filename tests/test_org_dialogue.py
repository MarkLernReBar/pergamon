"""Long, context-rich questions about legal entities.

A customer-style question rarely names its subject in the bare ``<field> of <name>``
shape. It introduces the entity through a role, a place, a legal-name restatement or an
appositive, then asks for several register fields. These cases hold the general shapes:
the extracted name must be the registrant alone, the register that publishes the asked
fields must be chosen, and a register without a searchable index must ask for the
identifier instead of guessing one.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import call
from pergamon.intents.organizations import OrganizationRoute, collect, interpret
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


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


def searched(question: str) -> tuple[str, RecordCall]:
    route = route_for(question)
    assert route.clarify is None and route.unsupported is None, (question, route)
    assert route.subject
    assert len(route.calls) == 1, (question, route.calls)
    assert route.calls[0].options.get("query") == route.subject or (
        route.calls[0].options.get("name") == route.subject
    ), (question, route.calls[0].options)
    return route.subject, route.calls[0]


@pytest.mark.parametrize(
    ("question", "provider", "capability", "name"),
    [
        (
            "For a vendor file I need the Dutch registration of Philips, the "
            "health-technology company whose legal name is Koninklijke Philips N.V. "
            "What is its LEI?",
            "gleif",
            "lei-records.search",
            "Koninklijke Philips N.V.",
        ),
        (
            "Sweden's engineering group Sandvik AB is on our supplier list. What LEI does "
            "it hold, and what street is its registered office?",
            "gleif",
            "lei-records.search",
            "Sandvik AB",
        ),
        (
            "I need the Norwegian registration for the shipbuilder Ulstein Group ASA. "
            "What organisation number does it carry?",
            "brreg-enhetsregisteret",
            "companies.search",
            "Ulstein Group ASA",
        ),
        (
            "SAP SE, the German software maker, appears in the register. What is its LEI?",
            "gleif",
            "lei-records.search",
            "SAP SE",
        ),
        (
            "The Gordon and Betty Moore Foundation, a California grantmaker, files with "
            "the IRS. What EIN is on its exemption record?",
            "propublica-nonprofits",
            "organizations.search",
            "Gordon and Betty Moore Foundation",
        ),
        (
            "The Indian Institute of Science, Bangalore's leading research university, has "
            "an entry in the research organisation registry. What ROR ID does it carry?",
            "ror",
            "organizations.search",
            "Indian Institute of Science",
        ),
        (
            "The LEGO Group's Danish parent company is LEGO A/S. What is its LEI?",
            "gleif",
            "lei-records.search",
            "LEGO A/S",
        ),
    ],
)
def test_long_questions_name_only_the_registrant(
    question: str, provider: str, capability: str, name: str
) -> None:
    subject, item = searched(question)
    assert (item.provider, item.capability) == (provider, capability)
    assert subject == name


def test_name_position_does_not_change_the_subject() -> None:
    shapes = (
        "BASF SE, a German chemicals group, holds an LEI. What is it?",
        "The German chemicals group BASF SE holds an LEI. What is it?",
        "I need the LEI of BASF SE, the German chemicals group.",
    )
    subjects = {searched(question)[0] for question in shapes}
    assert subjects == {"BASF SE"}


def test_register_is_chosen_by_the_fields_asked_for() -> None:
    # A legal-form abbreviation is part of the name that the register's index needs.
    subject, item = searched("What is the LEI of Sandvik AB?")
    assert subject == "Sandvik AB"
    assert (item.provider, item.capability) == ("gleif", "lei-records.search")

    subject, item = searched(
        "What does the Norwegian register show for the ferry operator Fjord1 ASA? "
        "Give its organisation number and the municipality of its registered address."
    )
    assert subject == "Fjord1 ASA"
    assert (item.provider, item.capability) == ("brreg-enhetsregisteret", "companies.search")

    subject, item = searched(
        "The French software house Dassault Systemes SE is on a contract file. "
        "What is its SIREN and NAF code?"
    )
    assert subject == "Dassault Systemes SE"
    assert (item.provider, item.capability) == (
        "fr-recherche-entreprises",
        "companies.search",
    )


def test_registers_without_a_search_index_ask_for_the_identifier() -> None:
    cases = {
        "What CNPJ is registered for the Brazilian retailer Magazine Luiza S.A.?": "CNPJ",
        "The Brazilian airline Azul S.A. files with the national register. "
        "Give me its CNPJ and registration date.": "CNPJ",
        "The Zoological Society of London is a registered charity in England and Wales. "
        "What is its charity number?": "charity number",
        "The Royal Society, the UK's national academy of sciences, is a registered charity. "
        "What is its charity number and legal form?": "charity number",
    }
    for question, field in cases.items():
        route = route_for(question)
        assert route.calls == [], question
        assert route.clarify, question
        assert field.casefold() in route.clarify.casefold(), (question, route.clarify)


def test_identifier_questions_read_one_record_directly() -> None:
    cases = {
        "LEI 529900T8BM49AURSDO55": ("gleif", "lei-records.get", {"lei": "529900T8BM49AURSDO55"}),
        "Which EIN is recorded under 94-2701513?": (
            "propublica-nonprofits",
            "organizations.get",
            {"ein": "942701513"},
        ),
        "ROR ID 04w9kkr77": ("ror", "organizations.get", {"ror_id": "04w9kkr77"}),
        "SIREN 552100554": (
            "fr-recherche-entreprises",
            "companies.get",
            {"siren": "552100554"},
        ),
        "CNPJ 11.222.333/0001-81": (
            "brasilapi",
            "companies.get",
            {"cnpj": "11222333000181"},
        ),
    }
    for question, (provider, capability, options) in cases.items():
        route = route_for(question)
        assert len(route.calls) == 1, question
        assert (route.calls[0].provider, route.calls[0].capability) == (provider, capability)
        for key, value in options.items():
            assert route.calls[0].options[key] == value


def test_a_spelled_out_legal_form_is_offered_as_a_second_attempt() -> None:
    route = route_for("What is the LEI of Sandvik AB?")
    assert route.calls[0].options["query"] == "Sandvik AB"
    queries = {alternative.options.get("query") for alternative in route.alternatives}
    assert "Sandvik Aktiebolag" in queries

    # A name that is already spelled out gets no invented variant.
    route = route_for("What is the LEI of Toyota Motor Credit Corporation?")
    assert route.alternatives
    assert {a.options.get("query") for a in route.alternatives} == {
        "Toyota Motor Credit Corporation"
    }


def test_unrelated_questions_are_not_intercepted() -> None:
    for question in (
        "What is the weather in Bergen?",
        "Who painted the Mona Lisa?",
        "What is the population of Cape Town?",
        "How long is the flight from Oslo to Rome?",
        "Show me the opening hours of the museum.",
    ):
        route = interpret(question)
        assert route is None or (not route.calls and route.clarify), (question, route)


def test_underspecified_requests_do_not_guess_a_registrant() -> None:
    for question in (
        "Find the foundation",
        "What is the registration number of the airline?",
        "Which company is the supplier that makes the bearings?",
        "Find the company that makes the pumps.",
    ):
        route = interpret(question)
        assert route is None or (not route.calls and route.clarify), (question, route)


def test_generated_calls_validate_against_the_registry(registry) -> None:
    for question in (
        "For a vendor file I need the Dutch registration of Philips, the "
        "health-technology company whose legal name is Koninklijke Philips N.V. What is its LEI?",
        "Sweden's engineering group Sandvik AB is on our supplier list. What LEI does it hold?",
        "I need the Norwegian registration for the shipbuilder Ulstein Group ASA. "
        "What organisation number does it carry?",
        "The Gordon and Betty Moore Foundation, a California grantmaker, files with the IRS. "
        "What EIN is on its exemption record?",
        "The Indian Institute of Science, Bangalore's leading research university, has an "
        "entry in the research organisation registry. What ROR ID does it carry?",
        "What CNPJ is registered for the Brazilian retailer Magazine Luiza S.A.?",
        "LEI 529900T8BM49AURSDO55",
        "ROR ID 04w9kkr77",
    ):
        route = route_for(question)
        for item in route.calls + route.alternatives:
            registry.validate(item)


# --------------------------------------------------------------------------- selection


class StubRun:
    def __init__(self, pages: dict[tuple[str, str], list[Record]]) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []
        self.reads: list[tuple[str, str]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        self.reads.append((item.provider, item.capability))
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return self._page(item)[:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [self._page(item)[:size] for item in items]


def record(
    identifier: str, title: str, *, identifiers: dict[str, str] | None = None, **facts: object
) -> Record:
    return Record(
        id=identifier,
        kind="organization",
        title=title,
        identifiers=identifiers or {},
        facts=facts,
    )


def named_route(
    subject: str, provider: str = "ror", capability: str = "organizations.search"
) -> OrganizationRoute:
    return OrganizationRoute(
        calls=[call(provider, capability, query=subject)],
        subject=subject,
    )


async def test_the_register_record_for_the_name_leads_the_rows() -> None:
    run = StubRun(
        {
            ("ror", "organizations.search"): [
                record("suffixed", "Contoso Marine AB", location="Bergen, Norway"),
                record("exact", "Contoso Marine", location="Oslo, Norway"),
            ]
        }
    )
    rows = await collect(run, named_route("Contoso Marine"))
    assert [row.key for row in rows] == ["exact", "suffixed"]


async def test_a_spelled_out_or_bracketed_legal_form_still_carries_the_name() -> None:
    run = StubRun(
        {
            ("gleif", "lei-records.search"): [
                record("de", "Northwind Aktiengesellschaft"),
                record("fr", "Fabrikam Holdings (FH)"),
                record("accent", "L'ORÉAL S.A."),
            ]
        }
    )

    async def rows_for(subject: str) -> list[str]:
        route = named_route(subject, "gleif", "lei-records.search")
        return [row.key for row in await collect(run, route)]

    assert await rows_for("Northwind AG") == ["de"]
    assert await rows_for("Fabrikam Holdings") == ["fr"]
    assert await rows_for("L'Oreal S.A.") == ["accent"]


async def test_a_name_mismatch_is_not_answered_from_another_register() -> None:
    run = StubRun(
        {
            ("fr-recherche-entreprises", "companies.search"): [
                record("other", "Contoso Industries")
            ],
            ("gleif", "lei-records.search"): [record("guess", "Contoso Holdings")],
        }
    )
    route = OrganizationRoute(
        calls=[call("fr-recherche-entreprises", "companies.search", query="Contoso Holdings")],
        alternatives=[call("gleif", "lei-records.search", query="Contoso Holdings")],
        subject="Contoso Holdings",
    )
    assert await collect(run, route) == []
    assert ("gleif", "lei-records.search") not in run.reads
    assert any("No returned record carries the requested name" in note[0] for note in run.notes)


async def test_the_selected_identifier_is_read_back_for_the_full_record() -> None:
    run = StubRun(
        {
            ("propublica-nonprofits", "organizations.search"): [
                record("200097189", "Northwind Foundation", identifiers={"ein": "20-0097189"})
            ],
            ("propublica-nonprofits", "organizations.get"): [
                record(
                    "200097189",
                    "Northwind Foundation",
                    identifiers={
                        "ein": "20-0097189",
                        "irs_ruling_date": "2004-06-01",
                    },
                    headquarters="1 HARBOUR WAY, 94105-3740",
                    location="San Francisco, CA",
                )
            ],
        }
    )
    route = named_route(
        "Northwind Foundation", "propublica-nonprofits", "organizations.search"
    )
    rows = await collect(run, route)
    assert len(rows) == 1
    assert rows[0].fields["identifiers"].value["irs_ruling_date"] == "2004-06-01"
    assert rows[0].fields["headquarters"].value == "1 HARBOUR WAY, 94105-3740"
    assert ("propublica-nonprofits", "organizations.get") in run.reads


async def test_an_ambiguous_name_is_not_narrowed_by_a_read_back() -> None:
    run = StubRun(
        {
            ("ror", "organizations.search"): [
                record("a", "Northwind Traders", identifiers={"ror": "01hhn8329"}),
                record("b", "Northwind Traders", identifiers={"ror": "03p74gp79"}),
            ],
            ("ror", "organizations.get"): [record("a", "Northwind Traders")],
        }
    )
    rows = await collect(run, named_route("Northwind Traders"))
    assert [row.key for row in rows] == ["a", "b"]
    assert ("ror", "organizations.get") not in run.reads
