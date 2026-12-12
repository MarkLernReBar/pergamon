"""Organization names announced after stacked field labels, and indirect descriptions.

These tests hold the general shapes, not particular subjects: a question may list
several registry fields before it names the organization, or it may describe what an
organization does instead of naming one. The first form must yield the name alone in
the search query; the second must ask for a name rather than fetch a guess.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import Route, call
from pergamon.intents.organizations import OrganizationRoute, collect, interpret
from pergamon.research import Record, RecordCall
from pergamon.run import Pick

# Field labels a caller may stack in front of a named subject. None of these words may
# survive into the search query.
FIELD_LABELS = (
    "LEI",
    "ROR ID",
    "SIREN",
    "registered office",
    "jurisdiction",
    "founding year",
    "city",
)

NAMES = (
    "Northwind Traders",
    "Contoso Holdings",
    "Fabrikam Research Institute",
    "Wide World Importers",
)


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


def searched(question: str) -> str:
    route = interpret(question)
    assert route is not None, question
    assert route.clarify is None and route.unsupported is None, (question, route)
    subject = route.subject or ""
    for label in FIELD_LABELS:
        assert label.casefold() not in subject.casefold(), (question, subject)
    assert any(value == subject for call in route.calls for value in call.options.values()), (
        question,
        subject,
        [call.options for call in route.calls],
    )
    return subject


@pytest.mark.parametrize("name", NAMES)
def test_stacked_fields_leave_only_the_name(name: str) -> None:
    assert searched(f"Find the LEI and the registered office of {name}.") == name
    assert searched(f"I need the LEI, the jurisdiction, and the address of {name}.") == name
    assert searched(f"What is the SIREN and the registered city of {name}?") == name
    assert (
        searched(f"In the register, what are the ROR ID and the founding year of {name}?") == name
    )


@pytest.mark.parametrize("name", NAMES)
def test_leading_context_before_a_named_subject(name: str) -> None:
    assert searched(f"For {name} in Germany, what is its ROR identifier?") == name
    assert searched(f"For the {name} in Germany, what is its ROR identifier?") == name
    assert searched(f"{name}, a German research institute, ROR ID") == name


def test_names_keep_their_own_connectors() -> None:
    assert searched("What is the ROR ID of the University of Oxford?") == ("University of Oxford")
    assert searched("Find the LEI for the Bank of England.") == "Bank of England"


def test_trailing_descriptor_is_not_part_of_the_name() -> None:
    assert (
        searched("Find the LEI for Northwind Traders, the German chemicals company.")
        == "Northwind Traders"
    )
    assert (
        searched("What is the SIREN of Contoso Holdings, the French banking group?")
        == "Contoso Holdings"
    )


@pytest.mark.parametrize(
    "question",
    (
        "I'm looking up the nonprofit that operates the museum — what is its EIN?",
        "Which company is the firm that makes the equipment?",
        "Find the organization which runs the ferry service.",
        "What is the EIN of the charity that funds the library?",
    ),
)
def test_indirect_descriptions_ask_instead_of_guessing(question: str) -> None:
    route = interpret(question)
    assert route is not None, question
    assert route.calls == [], (question, route.calls)
    assert route.clarify, (question, route)
    assert "name" in route.clarify.casefold()


def test_explicit_name_wins_over_a_description() -> None:
    route = interpret(
        "For the nonprofit that operates the museum, what is the EIN of the Northwind Society?"
    )
    assert route is not None and route.calls, route
    assert route.calls[0].options["query"] == "Northwind Society"
    assert route.clarify is None


def test_name_only_lookups_do_not_claim_a_unique_operator() -> None:
    route = interpret("Find the legal name of Northwind Traders.")
    assert route is not None
    assert route.unique is False
    assert route.kind == "lookup"


def test_new_name_shapes_validate_against_the_registry(registry) -> None:
    for question in (
        "Find the LEI and the registered office of Northwind Traders.",
        "I need the LEI, the jurisdiction, and the address of Contoso Holdings.",
        "What is the SIREN and the registered city of Fabrikam Research Institute?",
        "In the register, what are the ROR ID and the founding year of Wide World Importers?",
        "For the University of Oxford in the United Kingdom, what is its ROR identifier?",
    ):
        route = interpret(question)
        assert route is not None and route.calls, question
        for item in route.calls + route.alternatives:
            registry.validate(item)


# --------------------------------------------------------------------------- selection


class StubRun:
    """Just enough of Run for selection tests: paged reads and coverage notes."""

    def __init__(self, pages: dict[tuple[str, str], list[Record]]) -> None:
        self.pages = pages
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return self._page(item)[:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [self._page(item)[:size] for item in items]


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="organization", title=title, facts=facts)


def named_route(subject: str) -> OrganizationRoute:
    return OrganizationRoute(
        calls=[call("ror", "organizations.search", query=subject)],
        subject=subject,
    )


def test_named_entity_routes_declare_the_selection_rule() -> None:
    route = interpret("Find the ROR ID of the University of Oxford?")
    assert isinstance(route, OrganizationRoute)
    cohort = interpret("Find universities in Germany")
    assert cohort is not None and not isinstance(cohort, OrganizationRoute)
    assert isinstance(cohort, Route)


async def test_collect_drops_records_that_only_mention_the_name() -> None:
    run = StubRun(
        {
            ("ror", "organizations.search"): [
                record("exact", "Northwind University"),
                record("mention", "Northwind University Hospital"),
            ]
        }
    )
    rows = await collect(run, named_route("Northwind University"))
    assert [row.key for row in rows] == ["exact"]
    assert all(fact.confidence == "direct" for fact in rows[0].fields.values())
    assert not [note for note in run.notes if note[1] is True]


async def test_collect_reports_a_name_only_match_as_a_candidate() -> None:
    run = StubRun({("ror", "organizations.search"): [record("one", "Northwind Trading Partners")]})
    rows = await collect(run, named_route("Northwind Trading"))
    assert [row.key for row in rows] == ["one"]
    assert all(fact.confidence == "candidate" for fact in rows[0].fields.values())
    assert any(note[1] is True for note in run.notes)


async def test_collect_keeps_no_row_when_no_name_matches() -> None:
    run = StubRun({("ror", "organizations.search"): [record("other", "Contoso Institute")]})
    rows = await collect(run, named_route("Northwind Traders"))
    assert rows == []
    assert any("No returned record carries the requested name" in note[0] for note in run.notes)
    assert any(note[1] is True for note in run.notes)


async def test_collect_does_not_pick_one_of_several_same_name_records() -> None:
    run = StubRun(
        {
            ("ror", "organizations.search"): [
                record("a", "Northwind Traders", location="Oslo, Norway"),
                record("b", "Northwind Traders", location="Aarhus, Denmark"),
            ]
        }
    )
    rows = await collect(run, named_route("Northwind Traders"))
    assert [row.key for row in rows] == ["a", "b"]
    assert all(fact.confidence == "candidate" for row in rows for fact in row.fields.values())
    assert any(note[1] is True for note in run.notes)


async def test_collect_accepts_a_registers_legal_form_suffix() -> None:
    run = StubRun(
        {
            ("brreg-enhetsregisteret", "companies.search"): [
                record("equinor", "EQUINOR ASA"),
                record("mention", "EQUINOR ENERGY AS"),
            ]
        }
    )
    route = OrganizationRoute(
        calls=[call("brreg-enhetsregisteret", "companies.search", name="Equinor")],
        subject="Equinor",
    )
    rows = await collect(run, route)
    assert [row.key for row in rows] == ["equinor"]
    assert all(fact.confidence == "direct" for fact in rows[0].fields.values())


async def test_activity_filter_only_breaks_ties_when_the_request_specifies_a_bank():
    firm = record("a", "Example Europe", industry="64.19Z")
    firm.identifiers["naf"] = "64.19Z"
    property_owner = record("b","Example Europe",industry="68.20A")
    property_owner.identifiers["naf"]="68.20A"
    run = StubRun({("fr-recherche-entreprises","companies.search"):[property_owner,firm]})
    question = "Find the SIREN of Example Europe, the French banking group."
    route = interpret(question)
    assert isinstance(route, OrganizationRoute) and route.banking
    selected = await collect(run,route)
    assert [row.key for row in selected] == ["a"]
    unqualified = route.model_copy(update={"banking":False})
    both = await collect(run,unqualified)
    assert len(both) == 2 and all(row.fields["title"].confidence=="candidate" for row in both)
