"""Complementary holdings routing: inferred titles, geography and publisher fields."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import call
from pergamon.intents.holdings import (
    HoldingsRoute,
    _select,
    collect,
    interpret,
    wants_suggestion,
)
from pergamon.providers.factory import build_adapters
from pergamon.questions import Row
from pergamon.registry import ProviderRegistry
from pergamon.research import Record
from pergamon.run import Pick


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    gateway = HttpGateway(
        Settings(env="development"),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        yield ProviderRegistry(build_adapters(Settings(env="development"), gateway))
    finally:
        asyncio.run(gateway.close())


def _route(question: str, suggestion: str | None = None) -> HoldingsRoute:
    route = interpret(question, suggestion=suggestion)
    assert isinstance(route, HoldingsRoute), question
    return route


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


def test_description_routes_to_the_regional_museum_without_instruction_words() -> None:
    route = _route(
        "A nineteenth-century canvas of two women and a child in a garden is held by an "
        "Ohio art museum. What accession number and medium does its catalog give?"
    )
    assert route.collection == "art" and route.museum == "clevelandart"
    assert [item.provider for item in route.calls] == ["clevelandart"]
    query = str(route.calls[0].options["query"]).casefold()
    assert "accession" not in query and "catalog" not in query
    assert route.title is None


def test_unquoted_book_title_is_planned_as_publisher_fields() -> None:
    route = _route(
        "Look up the 1965 novel Dune by Frank Herbert in the open book catalog and "
        "report its work identifier."
    )
    assert route.collection == "book"
    assert route.title == "Dune" and route.creator == "Frank Herbert" and route.year == 1965
    query = str(route.calls[0].options["query"])
    assert query.startswith('title:"Dune"') and 'author:"Frank Herbert"' in query
    assert "report" not in query.casefold() and "identifier" not in query.casefold()


def test_film_description_skips_the_instruction_word_as_an_identifier() -> None:
    route = _route(
        "A silent short about a train arriving at a station survives in a public digital "
        "archive of films. Find it and give the archive item identifier and the catalogued title."
    )
    assert route.collection == "film"
    assert [(item.provider, item.capability) for item in route.calls] == [
        ("internetarchive", "items.search")
    ]
    query = str(route.calls[0].options["query"])
    assert "mediatype:(movies)" in query
    assert "identifier" not in query.casefold() and "catalogued" not in query.casefold()


def test_real_archive_identifier_still_defers_to_the_collection_parser() -> None:
    assert interpret("The archive item with identifier LSC112018 is a civil-defense film.") is None


def test_accession_number_infers_the_museum_from_geography() -> None:
    route = _route(
        "In an Ohio museum's open-access catalog, accession number 1932.7 identifies an "
        "oil painting by a European artist."
    )
    assert route.exact and route.museum == "clevelandart"
    assert [(item.provider, item.capability) for item in route.calls] == [
        ("clevelandart", "artworks.get")
    ]


@pytest.mark.parametrize(
    "question",
    (
        "Find the Cleveland Museum of Art accession 1958.39.",
        "Find the Art Institute of Chicago object 16568.",
        "Find paintings by Monet at the Cleveland Museum of Art.",
        "Find the painting at the Metropolitan Museum of Art.",
        "Find a painting contractor in Chicago.",
        "Search the Internet Archive for jazz recordings.",
    ),
)
def test_existing_or_out_of_scope_routes_are_left_alone(question: str) -> None:
    assert interpret(question) is None


def test_suggestion_is_requested_only_for_indirect_cases() -> None:
    assert wants_suggestion(
        "A canvas of a farm couple holding a pitchfork belongs to a major Chicago museum."
    )
    assert not wants_suggestion("Find the painting Nighthawks at the Art Institute of Chicago.")
    assert not wants_suggestion("Find paintings by Monet at the Cleveland Museum of Art.")
    assert not wants_suggestion("The archive item with identifier LSC112018 is a film.")
    assert not wants_suggestion("Find the painting at the Metropolitan Museum of Art.")


def test_generated_calls_are_registry_valid(registry: ProviderRegistry) -> None:
    questions = (
        "A canvas of a farm couple holding a pitchfork belongs to a major Chicago museum.",
        "Look up the 1965 novel Dune by Frank Herbert in the open book catalog.",
        "A silent short about a train arriving at a station survives in a digital film archive.",
        "In an Ohio museum's open-access catalog, accession number 1932.7 identifies a painting.",
    )
    for question in questions:
        route = _route(question)
        for item in (*route.calls, *route.alternatives):
            registry.validate(item)


def test_selection_requires_supported_title_creator_and_date() -> None:
    route = HoldingsRoute(
        collection="art",
        title="The Large Plane Trees",
        creator="Van Gogh",
        year=1889,
        calls=[call("clevelandart", "artworks.search", query="Van Gogh plane trees")],
    )
    right = Pick(
        0,
        _record(
            "clevelandart:1947.209",
            "The Large Plane Trees (Road Menders at Saint-Rémy)",
            authors=["Vincent van Gogh (Dutch, 1853–1890)"],
            published_at="1889-01-01T00:00:00Z",
        ),
    )
    unrelated = Pick(
        0,
        _record(
            "clevelandart:2015.152",
            "The Nymphs",
            authors=["Émile Bernard (French, 1868–1941)"],
            published_at="1890-01-01T00:00:00Z",
        ),
    )
    assert _select([unrelated, right], route, route.terms) is right
    assert _select([unrelated], route, route.terms) is None


def test_selection_prefers_the_final_work_over_its_study() -> None:
    route = HoldingsRoute(
        collection="art",
        title="A Sunday on La Grande Jatte — 1884",
        creator="Seurat",
        year=1884,
        calls=[call("artic", "artworks.search", query="Seurat Grande Jatte")],
    )
    final = Pick(
        0,
        _record(
            "artic:27992",
            "A Sunday on La Grande Jatte — 1884",
            authors=["Georges Seurat"],
            published_at="1884-01-01T00:00:00Z",
        ),
    )
    study = Pick(
        0,
        _record(
            "artic:61616",
            'Oil Sketch for "A Sunday on La Grande Jatte — 1884"',
            authors=["Georges Seurat"],
            published_at="1884-01-01T00:00:00Z",
        ),
    )
    assert _select([study, final], route, route.terms) is final


def test_row_cites_publisher_fields_through_pick_fact() -> None:
    route = HoldingsRoute(
        collection="book",
        title="Silent Spring",
        creator="Rachel Carson",
        calls=[call("openlibrary", "books.search", query='title:"Silent Spring"')],
    )
    pick = Pick(
        0,
        _record(
            "openlibrary:OL1884862W",
            "Silent Spring",
            authors=["Rachel Carson"],
            published_at="1962-01-01T00:00:00Z",
        ),
    )
    selected = _select([pick], route, route.terms)
    assert selected is pick
    row = Row(key=pick.record.id, fields={"title": pick.fact("title")})
    assert row.fields["title"].value == "Silent Spring"
    assert row.fields["title"].record_id == pick.record.id


def test_collect_notes_failure_instead_of_returning_an_unrelated_row() -> None:
    class Stub:
        def __init__(self, picks: list[Pick]) -> None:
            self._picks = picks
            self.notes: list[str] = []

        async def read(self, item: object, size: int = 10) -> list[Pick]:
            return self._picks

        async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
            return [self._picks]

        def note(self, message: str, *, incomplete: bool = False) -> None:
            self.notes.append(message)

    route = HoldingsRoute(
        collection="art",
        title="Nighthawks",
        creator="Edward Hopper",
        calls=[call("artic", "artworks.search", query="Edward Hopper Nighthawks")],
    )
    run = Stub([Pick(0, _record("artic:6565", "American Gothic", authors=["Grant Wood"]))])
    assert asyncio.run(collect(run, route)) == []  # type: ignore[arg-type]
    assert run.notes and "No publisher record" in run.notes[-1]


def test_exact_identifier_collect_returns_the_publisher_record() -> None:
    class Stub:
        def __init__(self, picks: list[Pick]) -> None:
            self._picks = picks
            self.notes: list[str] = []

        async def read(self, item: object, size: int = 10) -> list[Pick]:
            return self._picks

        async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
            return [self._picks]

        def note(self, message: str, *, incomplete: bool = False) -> None:
            self.notes.append(message)

    pick = Pick(
        0,
        _record(
            "clevelandart:1958.39",
            "The Red Kerchief",
            authors=["Claude Monet (French, 1840–1926)"],
            published_at="1868-01-01T00:00:00Z",
        ),
    )
    route = HoldingsRoute(
        collection="art",
        exact=True,
        calls=[call("clevelandart", "artworks.get", artwork_id="1958.39")],
    )
    rows = asyncio.run(collect(Stub([pick]), route))  # type: ignore[arg-type]
    assert rows and rows[0].key == "clevelandart:1958.39"
    assert rows[0].fields["title"].value == "The Red Kerchief"


def test_tied_catalog_titles_keep_accents_and_do_not_depend_on_result_order():
    route = HoldingsRoute(
        collection="book",
        title="Études",
        calls=[call("openlibrary", "books.search", query="Études")],
    )
    original = Pick(0, _record("book:a", "ÉTUDES"))
    other = Pick(0, _record("book:b", "Etudes"))
    assert _select([original, other], route, ()) == original
    assert _select([other, original], route, ()) == original
    duplicate = Pick(0, _record("book:c", "Études"))
    assert _select([duplicate, original], route, ()) is None


def test_artist_position_alone_never_establishes_a_title():
    route = HoldingsRoute(
        collection="art",
        creator="James Hall",
        calls=[call("artic", "artworks.search", query="James Hall figure water boat")],
    )
    wrong = Pick(0, _record("art:a", "Flower", authors=["James Hall"]))
    assert _select([wrong], route, ("figure", "water", "boat")) is None
